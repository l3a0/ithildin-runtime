"""Compare what an environment's account holds with what infra/ says, and report the result.

`.github/workflows/drift.yml` runs this on a schedule, once for each environment, as that
environment's drift role, which may read every root's state and what the account holds, and
write only its own report and its two metrics. A run does five things.

1. It asks GitHub which of the environment's roots an unfinished run of `infra.yml` on
   `main` is still to apply: a root whose apply job in that run has not completed, waiting
   for approval or not yet started included. A difference in such a root is the apply's own
   work, so it is reported in the account and pages no one. No workflow applies a bootstrap
   or a bucket root, so a run of `infra.yml` never holds back a difference in one. A root
   whose newest apply job that ran in a finished run, as `waits` reads it, ended on
   `Wait for the next window` has its
   changes held back the same way for `WAIT_HOLD` after it waited, since
   infra/ci/apply_retry.py runs it again in the window. A stale lock or a VM off its
   version still pages there, because a job that waited took no lock and rolled nothing
   out. Past the hold its changes page too, and the report says the apply waited and has
   not run since.
2. For each root the environment's state bucket holds a key for, it initialises the root
   against that key and plans with `-lock=false`, so it never writes state or a lock file.
   A lock file younger than `LOCK_AGE` holds back that root's differences the same way, as
   an apply from the laptop in flight. An older one is itself a difference, because no
   apply job runs that long, so a lock a cancelled apply, or a laptop apply left at its
   prompt, left behind pages.
3. For each VM group, it compares the launch template version the group names, the
   version each VM runs and the template's newest version with the newest version the
   code makes, which the VM root's state
   records. A rollout that failed or rolled back leaves them apart.
4. It writes one report to the log group `/ithildin/<environment>/drift`, a stream per run.
   The report names each root it read, each changed resource's address with any key
   replaced by `[…]`, its action and the names of its changed attributes, any VM group or
   VM off the newest version, and any lock older than `LOCK_AGE`. No change row holds an
   attribute's value. Any lines under a `No result` line in the report are the last 40 lines
   of the failing tool's output or error as the tool printed them, or of the traceback where
   a tool's answer could not be read, which can name an ARN or an account. A run whose report
   or metric write fails may write no such line, or only part of the lines under it, and its
   summary says why.
5. Only once it compared every root does it send `Ran`, which the silent alarm counts. It
   sends `Differences`, the number of differences found outside an apply of the root they
   sit in, which the found alarm pages on. It sends it before it writes the report, so a
   difference still pages when the report cannot be written. A run that could not compare a
   root sends no `Ran`, and once the bound in `infra/drift.json` passes with none, the silent
   alarm pages.

The repository is public, so the job's log and step summary say only pass, differences or
no result, with counts and the name of a root that could not be compared, and never an
account, an ARN, an address or a value. What OpenTofu and the AWS CLI print goes to the
report in the account, never to the log. Standard library only, so the workflow runs it
with the runner's own `python3`.

Usage: `python3 infra/ci/drift.py <environment>`, from the repository's root, with the
environment's inputs in the variables `INPUTS` names and the GitHub token in `GH_TOKEN`.
Exit 0 is a complete run, with or without differences, which page through their alarm,
and 2 is no result.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).parent))

from plan_summary import rows  # noqa: E402
from vm_rollout import versions  # noqa: E402

ROOT = Path(__file__).parents[2]
NAMESPACE = "Ithildin/Drift"
REGION = "us-east-1"

# An AWS CLI or OpenTofu error names a code such as AccessDenied or NoSuchBucket. A code is
# letters alone and starts with a capital, so no account id or bucket name can match, and
# one that follows a slash, a colon, a dot or a hyphen is part of an ARN or a name, such as
# a role named ExampleDenied, so it is not taken either.
ERROR_CODE = re.compile(
    r"(?<![\w/:.-])((?:NoSuch|Invalid)[A-Za-z]+|[A-Z][A-Za-z]+(?:Exception|Denied|NotFound|Expired)"
    r"|ExpiredToken|Throttling|RequestLimitExceeded)\b"
)

PASS, FOUND, NO_RESULT = 0, 1, 2

# The longest an apply job holds a root's lock. infra.yml's longest apply job times out at 155
# minutes, so a lock older than this was left behind, or is held by a laptop apply waiting at
# its prompt. tests/test_drift.py holds it above every apply job's timeout.
LOCK_AGE = timedelta(hours=3)

# What a tool's answer raises when it is not the shape the check reads, such as output
# that is not JSON or a time with no zone. Each one ends the run as no result.
UNREADABLE = (ValueError, KeyError, TypeError, AttributeError)


def tail(text: str) -> list[str]:
    """The last 40 lines of a tool's output or a traceback, indented under a no-result line."""
    return [f"  {line}" for line in text.splitlines()[-40:]]


class Root(NamedTuple):
    """One OpenTofu root: its folder, its key in the state bucket and its inputs."""

    name: str
    folder: str
    key: str
    # Each input the root needs, by the variable that names it and where its value comes
    # from: an environment variable the workflow sets from the drift environment's secrets.
    inputs: Mapping[str, str]
    # Whether the root holds a VM group, whose versions the run compares.
    vm: bool = False


# Each root of each environment, in the order the owner applies them. tests/test_drift.py
# holds each key to the root's backend block and to infra/modules/drift's state_keys.
ROOTS: dict[str, tuple[Root, ...]] = {
    "test": (
        Root(
            "bootstrap",
            "infra/test/bootstrap",
            "bootstrap/terraform.tfstate",
            {"state_bucket": "STATE_BUCKET"},
        ),
        Root("test", "infra/test", "test/terraform.tfstate", {}),
    ),
    "shadow": (
        Root(
            "bootstrap",
            "infra/shadow/bootstrap",
            "bootstrap/terraform.tfstate",
            {
                "state_bucket": "STATE_BUCKET",
                "lake_bucket": "LAKE_BUCKET",
                "push_destination_arn": "PUSH_DESTINATION_ARN",
            },
        ),
        Root(
            "bucket",
            "infra/shadow/bucket",
            "bucket/terraform.tfstate",
            {"promotion_principal_arns": "PROMOTION_PRINCIPAL_ARNS"},
        ),
        Root(
            "shadow",
            "infra/shadow",
            "shadow/terraform.tfstate",
            {
                "push_destination_arn": "PUSH_DESTINATION_ARN",
                "lake_bucket": "LAKE_BUCKET",
                "host_commit": "HOST_COMMIT",
            },
            vm=True,
        ),
    ),
    "paper": (
        Root(
            "bootstrap",
            "infra/paper/bootstrap",
            "bootstrap/terraform.tfstate",
            {
                "state_bucket": "STATE_BUCKET",
                "lake_bucket": "LAKE_BUCKET",
                "push_destination_arn": "PUSH_DESTINATION_ARN",
            },
        ),
        Root("bucket", "infra/paper/bucket", "bucket/terraform.tfstate", {}),
        Root(
            "paper",
            "infra/paper",
            "paper/terraform.tfstate",
            {"push_destination_arn": "PUSH_DESTINATION_ARN"},
        ),
        Root(
            "paper-vm",
            "infra/paper/vm",
            "paper-vm/terraform.tfstate",
            {"lake_bucket": "LAKE_BUCKET", "host_commit": "HOST_COMMIT"},
            vm=True,
        ),
    ),
}

# Every input variable the workflow sets, from the drift environment's secrets, apart from
# HOST_COMMIT, which the run computes.
INPUTS = ("STATE_BUCKET", "LAKE_BUCKET", "PUSH_DESTINATION_ARN", "PROMOTION_PRINCIPAL_ARNS")

# The files whose last commit the environment's VM fetches its host files at, as infra.yml's
# apply jobs compute it.
HOST_FILES = {
    "shadow": ("host/ithildin_host.py", "host/ithildin_provision.py", "host/shadow/"),
    "paper": ("host/ithildin_host.py", "host/ithildin_provision.py", "host/paper/"),
}

# The jobs of infra.yml that apply each environment, by their names, and the root each one
# applies. tests/test_drift.py holds each name to infra.yml and each root to the folder the
# job's steps name.
APPLY_JOBS = {
    "test": {"tofu apply (test)": "test"},
    "shadow": {"tofu apply (shadow)": "shadow"},
    "paper": {"tofu apply (paper)": "paper", "tofu apply (paper VM)": "paper-vm"},
}

# The statuses of a workflow run that has not finished, as GitHub's API names them.
UNFINISHED = ("in_progress", "queued", "waiting", "requested", "pending")
# The step an apply job ends on when infra/ci/apply_window.py found the window shut, and how
# long after such a job ended its root's difference still pages no one. The window between
# sessions is shut at most 13 hours on a weekday, from 05:00 to 18:00 New York time.
# infra/ci/apply_retry.py finds it open within one check of ten minutes, then starts each
# waiting job once the one before has ended, and none while a run of infra.yml is unfinished.
# So paper's VM job can start last, after shadow's apply of up to 155 minutes and paper's of up
# to 30, and itself take up to 155. 24 hours covers the wait, one check and all three jobs, and
# tests/test_drift.py reads those limits to hold it. Past it the difference pages, as a change
# that did not roll out.
WAIT_STEP = "Wait for the next window"
WAIT_HOLD = timedelta(hours=24)
# How many of infra.yml's finished runs on main the check reads for a job that waited.
FINISHED_READ = 30


class Done(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


Run = Callable[[Sequence[str], Mapping[str, str] | None], Done]


def run(args: Sequence[str], env: Mapping[str, str] | None = None) -> Done:
    # The GitHub token reaches gh alone, never OpenTofu, its providers or the AWS CLI.
    base = {k: v for k, v in os.environ.items() if args[0] == "gh" or k != "GH_TOKEN"}
    done = subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env={**base, **(env or {})},
    )
    return Done(done.returncode, done.stdout, done.stderr)


class NoResult(Exception):
    """A root could not be compared. Its message is safe for the public log."""


def code(text: str) -> str:
    """The first error code in a tool's message, or "no error code"."""
    found = ERROR_CODE.search(text or "")
    return found.group(1) if found else "no error code"


def applying(environment: str, call: Run = run) -> set[str]:
    """The environment's roots that an unfinished run of infra.yml on main is still to apply."""
    roots: set[str] = set()
    for status in UNFINISHED:
        done = call(
            [
                "gh",
                "api",
                "repos/{owner}/{repo}/actions/workflows/infra.yml/runs"
                f"?branch=main&status={status}&per_page=100",
            ],
            None,
        )
        if done.returncode != 0:
            raise NoResult(
                f"GitHub's runs of infra.yml could not be read, {code(done.stderr)}", done.stderr
            )
        for workflow_run in json.loads(done.stdout).get("workflow_runs", []):
            if workflow_run.get("event") == "pull_request":
                continue
            jobs = call(
                [
                    "gh",
                    "api",
                    f"repos/{{owner}}/{{repo}}/actions/runs/{workflow_run['id']}/jobs?per_page=100",
                ],
                None,
            )
            if jobs.returncode != 0:
                raise NoResult(
                    "the jobs of an unfinished run of infra.yml could not be read, "
                    f"{code(jobs.stderr)}",
                    jobs.stderr,
                )
            state = {j["name"]: j.get("status") for j in json.loads(jobs.stdout).get("jobs", [])}
            # A job not yet started, such as one waiting on validate or on approval, counts.
            roots |= {
                root
                for name, root in APPLY_JOBS[environment].items()
                if state.get(name) != "completed"
            }
    return roots


def waited(environment: str, call: Run = run, now: datetime | None = None) -> set[str]:
    """The environment's roots whose newest apply job, as `waits` reads it, waited, within the hold.

    A job that ended on `WAIT_STEP` less than `WAIT_HOLD` ago holds its root's changes back,
    as an apply in flight does.
    """
    now = now or datetime.now(UTC)
    return {root for root, ended in waits(environment, call).items() if held_back(ended, now)}


def hours(span: timedelta) -> str:
    """A span as a whole number of hours, as a report line says it."""
    return f"{int(span.total_seconds() // 3600)} hours"


def held_back(ended: datetime, now: datetime) -> bool:
    """Whether a job that waited and ended at `ended` still holds its root's changes back."""
    return now - ended < WAIT_HOLD


def waits(environment: str, call: Run = run) -> dict[str, datetime]:
    """Each of the environment's roots whose newest apply job waited, and when that job ended.

    It reads infra.yml's newest finished push and dispatch runs on main, and for each apply
    job of the environment takes the newest run where the job ran. A job skipped, or cancelled
    before it began, did not run, as infra/ci/apply_retry.py reads it too.
    """
    done = call(
        [
            "gh",
            "api",
            "repos/{owner}/{repo}/actions/workflows/infra.yml/runs"
            f"?branch=main&status=completed&per_page={FINISHED_READ}",
        ],
        None,
    )
    if done.returncode != 0:
        raise NoResult(
            f"GitHub's runs of infra.yml could not be read, {code(done.stderr)}", done.stderr
        )
    finished = [
        r
        for r in json.loads(done.stdout).get("workflow_runs", [])
        if r.get("event") in ("push", "workflow_dispatch")
    ]
    roots: dict[str, datetime] = {}
    pending = dict(APPLY_JOBS[environment])
    for workflow_run in finished:
        if not pending:
            break
        jobs = call(
            [
                "gh",
                "api",
                f"repos/{{owner}}/{{repo}}/actions/runs/{workflow_run['id']}/jobs?per_page=100",
            ],
            None,
        )
        if jobs.returncode != 0:
            raise NoResult(
                f"the jobs of a finished run of infra.yml could not be read, {code(jobs.stderr)}",
                jobs.stderr,
            )
        for job in json.loads(jobs.stdout).get("jobs", []):
            root = pending.get(job.get("name"))
            idle = job.get("conclusion") == "cancelled" and not job.get("steps")
            if root is None or job.get("conclusion") == "skipped" or idle:
                continue
            del pending[job["name"]]
            wait = any(
                step.get("name") == WAIT_STEP and step.get("conclusion") == "success"
                for step in job.get("steps") or []
            )
            ended = datetime.fromisoformat(job.get("completed_at") or "1970-01-01T00:00:00Z")
            if wait:
                roots[root] = ended
    return roots


def host_commit(environment: str, call: Run = run) -> str:
    done = call(["git", "log", "-1", "--format=%H", "--", *HOST_FILES[environment]], None)
    commit = done.stdout.strip()
    if done.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise NoResult(
            f"no commit changed {environment}'s host files in this checkout's history", done.stderr
        )
    return commit


def inputs(root: Root, given: Mapping[str, str]) -> dict[str, str]:
    """Each of the root's inputs as OpenTofu reads it, refusing one that is missing or empty."""
    out = {}
    for variable, source in root.inputs.items():
        value = given.get(source, "")
        if not value:
            raise NoResult(f"{root.name}: the input {source} is missing or empty")
        out[f"TF_VAR_{variable}"] = value
    return out


class Compared(NamedTuple):
    root: str
    # Each change as plan_summary's rows give it: address, action, attribute names.
    changes: list[tuple[str, str, str]]
    # Whether a lock younger than LOCK_AGE holds the root's state.
    locked: bool
    # A lock older than LOCK_AGE, which the report counts as a difference, or "".
    stale: str


def compare(
    root: Root, bucket: str, variables: Mapping[str, str], scratch: Path, call: Run = run
) -> Compared:
    """Plan one root without a lock, and return what it would change."""
    backend = scratch / f"{root.name}.tfbackend"
    backend.write_text(f'bucket = "{bucket}"\n')
    done = call(
        [
            "tofu",
            f"-chdir={root.folder}",
            "init",
            "-input=false",
            "-lockfile=readonly",
            f"-backend-config={backend}",
        ],
        None,
    )
    if done.returncode != 0:
        raise NoResult(f"{root.name}: tofu init failed, {code(done.stderr)}", done.stderr)
    lock = call(
        [
            "aws",
            "s3api",
            "head-object",
            "--bucket",
            bucket,
            "--key",
            f"{root.key}.tflock",
            "--output",
            "json",
        ],
        None,
    )
    absent = "Not Found" in lock.stderr or "(404)" in lock.stderr
    if lock.returncode != 0 and not absent:
        raise NoResult(
            f"{root.name}: whether its state is locked could not be read, {code(lock.stderr)}",
            lock.stderr,
        )
    stale = ""
    if lock.returncode == 0:
        try:
            taken = datetime.fromisoformat(json.loads(lock.stdout)["LastModified"])
            age = datetime.now(UTC) - taken
        except UNREADABLE as error:
            raise NoResult(f"{root.name}: its lock's age could not be read", lock.stdout) from error
        if age > LOCK_AGE:
            stale = (
                f"{root.name}: its state has been locked since {taken:%Y-%m-%dT%H:%MZ}, "
                f"by the lock {root.key}.tflock of the root in {root.folder}"
            )
    plan = scratch / f"{root.name}.tfplan"
    done = call(
        [
            "tofu",
            f"-chdir={root.folder}",
            "plan",
            "-input=false",
            "-lock=false",
            "-detailed-exitcode",
            f"-out={plan}",
        ],
        variables,
    )
    if done.returncode not in (0, 2):
        raise NoResult(f"{root.name}: tofu plan failed, {code(done.stderr)}", done.stderr)
    shown = call(["tofu", f"-chdir={root.folder}", "show", "-json", str(plan)], None)
    if shown.returncode != 0:
        raise NoResult(f"{root.name}: tofu show failed, {code(shown.stderr)}", shown.stderr)
    # rows() already leaves out a resource the plan leaves alone. A data source read at the
    # apply changes nothing in the account, so it is no difference either.
    changes = [r for r in rows(json.loads(shown.stdout)) if r[1] != "read"]
    return Compared(root.name, changes, lock.returncode == 0 and not stale, stale)


def aws(args: Sequence[str], call: Run = run) -> dict:
    done = call(["aws", *args, "--output", "json"], None)
    if done.returncode != 0:
        raise NoResult(f"aws {args[0]} {args[1]} failed, {code(done.stderr)}", done.stderr)
    return json.loads(done.stdout or "{}")


def vm_versions(root: Root, call: Run = run) -> list[str]:
    """Each VM group or VM off the newest launch template version the code makes."""
    done = call(["tofu", f"-chdir={root.folder}", "output", "-json", "vm"], None)
    if done.returncode != 0:
        raise NoResult(
            f"{root.name}: the VM's output could not be read, {code(done.stderr)}", done.stderr
        )
    vm = json.loads(done.stdout)
    newest = str(vm["latest_version"])
    read = versions(vm["group"], vm["launch_template"], lambda args: aws(args, call))
    if not read.named or not read.newest:
        return [f"{root.name}: the VM group or its launch template is gone"]
    off = []
    if read.newest != newest:
        off.append(
            f"{root.name}: the launch template's newest version is {read.newest}, "
            f"the code's {newest}"
        )
    if read.named != newest:
        off.append(
            f"{root.name}: the VM group names launch template version {read.named}, not {newest}"
        )
    off += [
        f"{root.name}: a VM runs launch template version {running}, not {newest}"
        for running in read.running
        if running != newest
    ]
    return off


def report(environment: str, lines: Sequence[str], call: Run = run) -> None:
    """Write the run's report to its own stream in the environment's log group."""
    group = f"/ithildin/{environment}/drift"
    started = time.strftime("%Y-%m-%dT%H-%M-%SZ", time.gmtime())
    stream = f"{started}-{os.environ.get('GITHUB_RUN_ID', 'local')}"
    aws(["logs", "create-log-stream", "--log-group-name", group, "--log-stream-name", stream], call)
    now = int(time.time() * 1000)
    # CloudWatch takes at most 256 KiB in one call, so a long report goes in parts.
    events = [{"timestamp": now, "message": line[:8000]} for line in lines] or [
        {"timestamp": now, "message": "empty"}
    ]
    for start in range(0, len(events), 500):
        aws(
            [
                "logs",
                "put-log-events",
                "--log-group-name",
                group,
                "--log-stream-name",
                stream,
                "--log-events",
                json.dumps(events[start : start + 500]),
            ],
            call,
        )


def metric(name: str, value: int, call: Run = run) -> None:
    aws(
        [
            "cloudwatch",
            "put-metric-data",
            "--namespace",
            NAMESPACE,
            "--metric-name",
            name,
            "--value",
            str(value),
        ],
        call,
    )


class Outcome(NamedTuple):
    status: int
    summary: str


def check(environment: str, given: Mapping[str, str], scratch: Path, call: Run = run) -> Outcome:
    """Compare every root of the environment, report in the account, and send the metrics."""
    lines: list[str] = [f"{environment}: drift check of {len(ROOTS[environment])} roots"]
    differences = 0
    compared = 0
    failed = ""
    in_flight: set[str] = set()
    held: set[str] = set()
    try:
        in_flight = applying(environment, call)
        if in_flight:
            lines.append(
                f"An apply of {', '.join(sorted(in_flight))} is unfinished, "
                "so a difference there pages no one."
            )
        now = datetime.now(UTC)
        for root, ended in sorted(waits(environment, call).items()):
            if root in in_flight:
                continue
            since = ended.strftime("%Y-%m-%d %H:%M UTC")
            if held_back(ended, now):
                held.add(root)
                lines.append(
                    f"An apply of {root} waits for the next window between sessions, since "
                    f"{since}, so a change there pages no one for {hours(WAIT_HOLD)} "
                    "after it waited."
                )
            else:
                lines.append(
                    f"An apply of {root} waited at {since} and has not run since, so a change "
                    "there pages, as one that did not roll out."
                )
        commit = host_commit(environment, call) if environment in HOST_FILES else ""
    except UNREADABLE:
        failed = "GitHub's answer on the runs of infra.yml could not be read"
        lines.append(f"No result: {failed}")
        lines.extend(tail(traceback.format_exc()))
        commit = ""
    except NoResult as error:
        failed = str(error.args[0])
        lines.append(f"No result: {failed}")
        lines.extend(tail("".join(error.args[1:])))
        commit = ""
    if not failed:
        for root in ROOTS[environment]:
            try:
                variables = inputs(root, {**given, "HOST_COMMIT": commit})
                found = compare(root, given.get("STATE_BUCKET", ""), variables, scratch, call)
                off = vm_versions(root, call) if root.vm else []
            except UNREADABLE as error:
                failed = f"{root.name}: a tool's answer could not be read, {type(error).__name__}"
                lines.append(f"No result: {failed}")
                lines.extend(tail(traceback.format_exc()))
                break
            except NoResult as error:
                failed = str(error.args[0])
                lines.append(f"No result: {failed}")
                lines.extend(tail("".join(error.args[1:])))
                break
            compared += 1
            root_applying = root.name in in_flight or found.locked
            off += [found.stale] if found.stale else []
            lines.append(
                f"{root.name}: {len(found.changes)} changes, {len(off)} versions off"
                + (", while an apply is in flight" if root_applying else "")
                + (", while its apply waits" if root.name in held and not root_applying else "")
            )
            lines.extend(
                f"  {address} | {action} | {names}" for address, action, names in found.changes
            )
            lines.extend(f"  {line}" for line in off)
            if not root_applying:
                differences += len(off) + (0 if root.name in held else len(found.changes))
    complete = compared == len(ROOTS[environment])
    try:
        # Differences goes first, so a report that cannot be written still lets a difference
        # page through the found alarm.
        metric("Differences", differences, call)
        report(environment, lines, call)
        if complete:
            metric("Ran", 1, call)
    except NoResult as error:
        return Outcome(
            NO_RESULT, f"no result: the report or a metric could not be written, {error.args[0]}"
        )
    except ValueError as error:
        # The check reads nothing from these answers but whether they parse, so ValueError
        # is the only error a parse raises here, short of nesting deep enough to exhaust the
        # stack, which ends the job with a traceback and no Ran.
        return Outcome(
            NO_RESULT,
            "no result: a report or metric call answered, "
            f"but its answer could not be read, {type(error).__name__}",
        )
    if not complete:
        return Outcome(
            NO_RESULT,
            f"no result: compared {compared} of {len(ROOTS[environment])} roots. {failed}",
        )
    if differences:
        return Outcome(
            FOUND,
            f"differences: {differences} found in {compared} roots, outside an apply",
        )
    return Outcome(
        PASS, f"pass: compared {compared} roots" + (", an apply in flight" if in_flight else "")
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in ROOTS:
        print(f"usage: drift.py {{{','.join(ROOTS)}}}", file=sys.stderr)
        return NO_RESULT
    scratch = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "drift"
    scratch.mkdir(parents=True, exist_ok=True)
    outcome = check(args[0], {k: os.environ.get(k, "") for k in INPUTS}, scratch)
    print(f"{args[0]}: {outcome.summary}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"Drift check of {args[0]}: {outcome.summary}\n")
    # A found difference pages through its alarm, so the job stays green, and GitHub sends
    # no mail for each run until the difference is put right. A run with no result fails.
    return NO_RESULT if outcome.status == NO_RESULT else PASS


if __name__ == "__main__":
    sys.exit(main())
