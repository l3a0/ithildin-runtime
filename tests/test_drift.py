"""The drift check reads every root, pages what it should, and keeps every value in the account.

`infra/ci/drift.py` plans each root of an environment without a lock, as that environment's
drift role, and reports in the account. These cases hold five things.

1. Its list of roots agrees with the roots on disk, their backends, their inputs, the drift
   role's grants and infra.yml's apply jobs, so a root added later is checked or fails here.
2. A run sends `Ran` only once it compared every root, and counts a difference only outside
   an apply, so a partial run pages through the silent alarm and an apply pages no one.
3. Nothing it prints names an address or a value, which the public log would carry.
4. No resource OpenTofu manages here keeps a secret in its state, which the drift role reads.
5. The drift role can read every resource a bootstrap declares, so a resource added without
   its grant fails here rather than leaving the check with no result.

The calls to OpenTofu, the AWS CLI, git and GitHub go through a fake that answers each by
its arguments, so no case reaches a network.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

from tests.test_shadow_bootstrap import allowed

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("drift", ROOT / "infra" / "ci" / "drift.py")
assert _SPEC is not None and _SPEC.loader is not None
drift = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = drift
_SPEC.loader.exec_module(drift)

TIMING = json.loads((ROOT / "infra" / "drift.json").read_text())
WORKFLOW = yaml.safe_load((ROOT / ".github" / "workflows" / "drift.yml").read_text())
INFRA_YML = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
PINNED = ROOT / "infra" / "modules" / "bootstrap" / "tests" / "policies"
TEST_PINNED = ROOT / "infra" / "test" / "bootstrap" / "tests" / "policies" / "drift.json"
GIVEN = {
    "STATE_BUCKET": "example-state",
    "LAKE_BUCKET": "example-lake",
    "PUSH_DESTINATION_ARN": "arn:aws:events:us-east-1:123456789012:api-destination/x/1",
    "PROMOTION_PRINCIPAL_ARNS": '["arn:aws:iam::123456789012:role/ithildin-paper-promotion"]',
}
SECRET_VALUE = "s3cr3t-value-never-printed"


def _text(folder: Path) -> str:
    return "\n".join(p.read_text() for p in sorted(folder.glob("*.tf")))


# What the roots and the workflows say.


def test_each_root_is_every_root_on_disk_with_its_backends_key() -> None:
    found = {}
    for main in sorted((ROOT / "infra").rglob("*.tf")):
        if ".terraform" in main.parts or "modules" in main.parts:
            continue
        key = re.search(r'backend "s3" \{[^}]*?\bkey\s*=\s*"([^"]+)"', main.read_text(), re.S)
        if key:
            found[main.parent.relative_to(ROOT).as_posix()] = key.group(1)
    listed = {r.folder: r.key for roots in drift.ROOTS.values() for r in roots}
    assert listed == found


# The inputs with a default that the owner's apply sets all the same, so the check plans with
# the value the account holds. Shadow's bucket admits paper's promotion role once paper's
# bootstrap made it.
SET_DESPITE_A_DEFAULT = {"infra/shadow/bucket": {"promotion_principal_arns"}}


@pytest.mark.parametrize("environment", sorted(drift.ROOTS))
def test_each_roots_inputs_are_its_variables_with_no_default_and_those_listed(
    environment: str,
) -> None:
    for root in drift.ROOTS[environment]:
        text = _text(ROOT / root.folder)
        blocks = re.findall(r'^variable\s+"([a-z_]+)"\s+\{\n(.*?)^\}', text, re.M | re.S)
        needed = {n for n, body in blocks if not re.search(r"^\s*default\s*=", body, re.M)}
        extra = SET_DESPITE_A_DEFAULT.get(root.folder, set())
        assert extra <= {n for n, _ in blocks}, root.name
        assert set(root.inputs) == needed | extra, root.name
        assert set(root.inputs.values()) <= {*drift.INPUTS, "HOST_COMMIT"}, root.name


def test_the_drift_role_reads_exactly_each_roots_state_and_lock() -> None:
    files = {"test": TEST_PINNED, **{e: PINNED / e / "drift.json" for e in ("shadow", "paper")}}
    for environment, path in files.items():
        statement = json.loads(path.read_text())["Statement"][0]
        assert statement["Sid"] == "ReadEveryRootsStateAndWhetherItIsLocked"
        keys = [r.key for r in drift.ROOTS[environment]]
        assert statement["Resource"] == [
            f"arn:aws:s3:::example-state/{k}{lock}" for k in keys for lock in ("", ".tflock")
        ]


def test_each_vm_root_is_the_one_whose_output_names_the_vm() -> None:
    for roots in drift.ROOTS.values():
        for root in roots:
            holds = bool(re.search(r'^output\s+"vm"', _text(ROOT / root.folder), re.M))
            assert root.vm == holds, root.name


def test_the_apply_jobs_are_infra_ymls_and_name_their_environment() -> None:
    names = {job["name"]: job.get("environment") for job in INFRA_YML["jobs"].values()}
    applies = {name for name in names if name.startswith("tofu apply")}
    assert {n for jobs in drift.APPLY_JOBS.values() for n in jobs} == applies
    for environment, jobs in drift.APPLY_JOBS.items():
        for name in jobs:
            assert names[name] in (environment, f"{environment}-vm"), name


def test_each_apply_job_holds_back_the_root_whose_folder_it_applies() -> None:
    jobs = {job["name"]: job for job in INFRA_YML["jobs"].values()}
    for environment, applies in drift.APPLY_JOBS.items():
        folders = {r.name: r.folder for r in drift.ROOTS[environment]}
        for name, root in applies.items():
            steps = json.dumps(jobs[name]["steps"])
            # The job's steps name its root's folder, and no other root of the environment's.
            assert re.search(rf"{re.escape(folders[root])}(?![/\w-])", steps), name
            for other, folder in folders.items():
                if other != root:
                    assert not re.search(rf"{re.escape(folder)}(?![/\w-])", steps), (name, other)
    # No workflow applies a bootstrap or a bucket root, so no job holds one back.
    held = {root for applies in drift.APPLY_JOBS.values() for root in applies.values()}
    assert not held & {"bootstrap", "bucket"}


def test_a_lock_is_stale_once_older_than_every_apply_jobs_timeout() -> None:
    longest = max(
        job["timeout-minutes"]
        for job in INFRA_YML["jobs"].values()
        if job["name"] in {n for jobs in drift.APPLY_JOBS.values() for n in jobs}
    )
    assert drift.LOCK_AGE.total_seconds() / 60 > longest


def test_the_host_files_are_the_ones_infra_yml_finds_the_commit_by() -> None:
    text = (ROOT / ".github" / "workflows" / "infra.yml").read_text()
    for environment, files in drift.HOST_FILES.items():
        assert f'git log -1 --format=%H -- {" ".join(files)})"' in text, environment


def test_the_schedule_and_the_bound_are_infra_drift_jsons() -> None:
    assert WORKFLOW[True]["schedule"] == [{"cron": TIMING["schedule"]}]
    # The silent alarm's period is the bound, and CloudWatch takes at most a day for one
    # period of one evaluation. GitHub drops scheduled runs under load, so the bound spans
    # many slots of the schedule, which runs every 15 minutes.
    assert TIMING["schedule"] == "*/15 * * * *"
    assert isinstance(TIMING["bound_hours"], int)
    assert 1 <= TIMING["bound_hours"] <= 24
    # A bound of at least four hours spans 16 slots, so GitHub would have to drop 16 runs in
    # a row before the silent alarm paged a healthy check.
    assert TIMING["bound_hours"] * 4 >= 16
    # The tests move with the bound, and only the drill for a missing result shows when
    # CloudWatch really pages. So a new bound changes this pin too, and once it is applied to
    # each account the drift part of docs/halts-and-drills.md's row "A scheduled check's
    # result is missing past its bound" runs again and posts its times on #643.
    assert TIMING["bound_hours"] == 24


def test_each_job_runs_its_environment_with_that_environments_role_and_secrets() -> None:
    for environment in drift.ROOTS:
        job = WORKFLOW["jobs"][f"drift-{environment}"]
        assert job["environment"] == f"{environment}-drift"
        assert job["concurrency"]["group"] == f"drift-{environment}"
        steps = job["steps"]
        role = [s for s in steps if s.get("uses", "").startswith("aws-actions/")][0]
        upper = environment.upper()
        assert role["with"]["role-to-assume"] == f"${{{{ secrets.AWS_{upper}_DRIFT_ROLE_ARN }}}}"
        assert role["with"]["mask-aws-account-id"] is True
        (compare,) = [s for s in steps if "drift.py" in s.get("run", "")]
        assert compare["run"] == f"python3 infra/ci/drift.py {environment}"
        needed = {i for r in drift.ROOTS[environment] for i in r.inputs.values()} - {"HOST_COMMIT"}
        assert set(compare["env"]) - {"GH_TOKEN"} == needed | {"STATE_BUCKET"}
        refused = [s for s in steps if s.get("name") == "Refuse an empty secret"][0]
        for value in compare["env"].values():
            secret = re.fullmatch(r"\$\{\{ secrets\.([A-Z_]+) \}\}", value)
            if secret:
                assert secret.group(1) in refused["run"], secret.group(1)
        # A root whose VM fetches the host's files needs the history to find their commit.
        checkout = steps[0]["with"]
        assert (checkout.get("fetch-depth") == 0) == (environment in drift.HOST_FILES)


def test_no_drift_job_joins_an_applys_concurrency_group() -> None:
    applies = {
        (job.get("concurrency") or {}).get("group")
        for job in INFRA_YML["jobs"].values()
        if job["name"].startswith("tofu apply")
    }
    drifts = {job["concurrency"]["group"] for job in WORKFLOW["jobs"].values()}
    assert not drifts & applies
    assert all(not job["concurrency"]["cancel-in-progress"] for job in WORKFLOW["jobs"].values())


def test_the_drift_roles_subject_prefix_is_the_bootstraps() -> None:
    prefix = re.compile(r'github_subject_prefix\s*=\s*"([^"]+)"')
    found = {
        p.relative_to(ROOT).as_posix(): prefix.search(p.read_text()).group(1)  # type: ignore[union-attr]
        for p in (
            ROOT / "infra/modules/drift/main.tf",
            ROOT / "infra/modules/bootstrap/roles.tf",
            ROOT / "infra/test/bootstrap/roles.tf",
        )
    }
    assert len(set(found.values())) == 1, found


# No resource OpenTofu manages here keeps a secret in its state, which the drift role reads.
SECRET_TYPES = {
    "aws_ssm_parameter",
    "aws_secretsmanager_secret_version",
    "aws_iam_access_key",
    "aws_iam_user_login_profile",
    "aws_db_instance",
    "aws_rds_cluster",
    "random_password",
    "tls_private_key",
    "aws_cloudwatch_event_connection",
    "aws_iam_service_specific_credential",
    "aws_cognito_user_pool_client",
    "aws_kms_secrets",
}


# The one parameter the code declares: each container's restart switch, a String of on or off,
# which the drift role may read and no secret.
RESTART_SWITCHES = ROOT / "infra" / "modules" / "bootstrap" / "restart.tf"


def _declared_types(skip: Path | None = RESTART_SWITCHES) -> set[str]:
    found = set()
    for path in (ROOT / "infra").rglob("*.tf"):
        if ".terraform" in path.parts or path == skip:
            continue
        text = re.sub(r"^\s*#.*$", "", path.read_text(), flags=re.M)
        found |= set(re.findall(r'^\s*(?:resource|data|ephemeral)\s+"([a-z0-9_]+)"', text, re.M))
    return found


def test_no_resource_or_data_source_here_keeps_a_secret_in_state() -> None:
    assert _declared_types() & SECRET_TYPES == set()
    # The restart switches' file declares one parameter, a plain String under restart/.
    switches = re.sub(r"^\s*#.*$", "", RESTART_SWITCHES.read_text(), flags=re.M)
    declared = re.findall(r'^\s*(?:resource|data|ephemeral)\s+"([a-z0-9_]+)"', switches, re.M)
    assert declared == ["aws_ssm_parameter"]
    assert re.findall(r'^\s*type\s*=\s*"(\w+)"', switches, re.M) == ["String"]
    assert '/restart/${each.key}"' in switches
    assert _declared_types(skip=None) & SECRET_TYPES == {"aws_ssm_parameter"}
    # The scan reads what it should: a type every VM root declares is found.
    assert {"aws_launch_template", "aws_caller_identity"} <= _declared_types()


# A fake of every call the script makes, answering each by its arguments.


class Fake:
    def __init__(
        self,
        *,
        plans: Mapping[str, dict] | None = None,
        failing: Sequence[str] = (),
        locked: Sequence[str] = (),
        stale: Sequence[str] = (),
        lock_times: Mapping[str, str] | None = None,
        unfinished_apply: str | None = None,
        run_status: str = "waiting",
        github_fails: bool = False,
        fail: Mapping[str, str] | None = None,
        vm: Mapping[str, str] | None = None,
    ) -> None:
        self.plans = plans or {}
        self.failing = set(failing)
        self.locked = set(locked)
        self.stale = set(stale)
        # A root's lock file and the LastModified its head-object answers, as written.
        self.lock_times = dict(lock_times or {})
        self.unfinished_apply = unfinished_apply
        self.run_status = run_status
        self.github_fails = github_fails
        # A call to fail, by its verb, and the error it fails with.
        self.fail = dict(fail or {})
        # newest is the version the code makes, held the template's newest in AWS.
        self.vm = {"named": "3", "newest": "3", "running": "3", **(vm or {})}
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []
        self.metrics: dict[str, int] = {}
        self.report: list[str] = []
        self.planning: str | None = None

    def __call__(self, args: Sequence[str], env: Mapping[str, str] | None) -> drift.Done:
        args = list(args)
        self.calls.append((args, dict(env) if env is not None else None))
        tool = args[0]
        verb = args[2] if len(args) > 2 else ""
        if tool == "gh" and args[2].endswith("/jobs?per_page=100"):
            verb = "jobs"
        if verb in self.fail:
            return drift.Done(1, "", self.fail[verb])
        if tool == "gh":
            if self.github_fails:
                return drift.Done(1, "", "HTTP 401: Bad credentials (AuthorizationDenied)")
            if verb == "jobs":
                # Past validate, a run lists every job, a skipped one as completed.
                jobs = [
                    {"name": n, "status": "waiting" if n == self.unfinished_apply else "completed"}
                    for names in drift.APPLY_JOBS.values()
                    for n in names
                ]
                return drift.Done(0, json.dumps({"jobs": jobs}), "")
            # GitHub lists only the runs in the status the query names.
            asked = re.search(r"status=(\w+)", args[2]).group(1)
            runs = []
            if self.unfinished_apply and asked == self.run_status:
                runs = [{"id": 7, "status": self.run_status, "event": "push"}]
            return drift.Done(0, json.dumps({"workflow_runs": runs}), "")
        if tool == "git":
            return drift.Done(0, "a" * 40 + "\n", "")
        if tool == "tofu":
            folder = args[1].removeprefix("-chdir=")
            name = next(r.name for rs in drift.ROOTS.values() for r in rs if r.folder == folder)
            if verb == "plan" and name in self.failing:
                return drift.Done(1, "", f"Error: reading bucket {SECRET_VALUE}: AccessDenied")
            if verb == "plan":
                self.planning = name
                return drift.Done(2 if self.plans.get(name) else 0, "", "")
            if verb == "show":
                return drift.Done(0, json.dumps(self.plans.get(name, {})), "")
            if verb == "output":
                vm = {
                    "group": "g",
                    "launch_template": "lt",
                    "latest_version": int(self.vm["newest"]),
                }
                return drift.Done(0, json.dumps(vm), "")
            return drift.Done(0, "", "")
        if tool == "aws":
            service, operation = args[1], args[2]
            if (service, operation) == ("s3api", "head-object"):
                key = args[args.index("--key") + 1]
                taken = {
                    **{r: "2026-01-01T10:00:00+00:00" for r in self.stale},
                    **{r: datetime.now(UTC).isoformat() for r in self.locked},
                    **self.lock_times,
                }
                for r, when in taken.items():
                    if key == f"{r}/terraform.tfstate.tflock":
                        return drift.Done(0, json.dumps({"LastModified": when}), "")
                return drift.Done(
                    254, "", "An error occurred (404) when calling HeadObject: Not Found"
                )
            if operation == "describe-auto-scaling-groups":
                group = {
                    "LaunchTemplate": {"Version": self.vm["named"]},
                    "Instances": [{"LaunchTemplate": {"Version": self.vm["running"]}}],
                }
                groups = [] if self.vm.get("gone") else [group]
                return drift.Done(0, json.dumps({"AutoScalingGroups": groups}), "")
            if operation == "describe-launch-templates":
                held = {"LatestVersionNumber": int(self.vm.get("held", self.vm["newest"]))}
                return drift.Done(0, json.dumps({"LaunchTemplates": [held]}), "")
            if operation == "put-log-events":
                events = json.loads(args[args.index("--log-events") + 1])
                self.report += [e["message"] for e in events]
                return drift.Done(0, "{}", "")
            if operation == "put-metric-data":
                name = args[args.index("--metric-name") + 1]
                self.metrics[name] = int(args[args.index("--value") + 1])
                return drift.Done(0, "{}", "")
            return drift.Done(0, "{}", "")
        raise AssertionError(args)


def _changed(address: str = 'aws_iam_role.each["secret-name"]') -> dict:
    return {
        "resource_changes": [
            {
                "address": address,
                "change": {
                    "actions": ["update"],
                    "before": {"max_session_duration": 3600, "description": SECRET_VALUE},
                    "after": {"max_session_duration": 7200, "description": SECRET_VALUE},
                },
            },
            {"address": "data.aws_region.here", "change": {"actions": ["read"]}},
            {"address": "aws_sns_topic.alarms", "change": {"actions": ["no-op"]}},
        ]
    }


def _check(environment: str, fake: Fake, tmp_path: Path, given: Mapping[str, str] = GIVEN):
    return drift.check(environment, given, tmp_path, fake)


@pytest.mark.parametrize("environment", sorted(drift.ROOTS))
def test_a_run_that_compared_every_root_and_found_nothing_sends_ran(environment, tmp_path) -> None:
    fake = Fake()
    outcome = _check(environment, fake, tmp_path)
    assert outcome.status == drift.PASS
    assert fake.metrics == {"Differences": 0, "Ran": 1}
    plans = [a for a, _ in fake.calls if a[0] == "tofu" and a[2] == "plan"]
    assert len(plans) == len(drift.ROOTS[environment])
    # Every plan reads without a lock, and nothing applies, imports or writes state.
    assert all("-lock=false" in a for a in plans)
    verbs = {a[2] for a, _ in fake.calls if a[0] == "tofu"}
    assert verbs == {"init", "plan", "show", *({"output"} if environment != "test" else set())}
    assert not [a for a, _ in fake.calls if a[0] == "aws" and a[2] not in drift_reads_and_writes()]


def drift_reads_and_writes() -> set[str]:
    return {
        "head-object",
        "describe-auto-scaling-groups",
        "describe-launch-templates",
        "create-log-stream",
        "put-log-events",
        "put-metric-data",
    }


def test_a_difference_outside_an_apply_is_counted_and_pages(tmp_path) -> None:
    fake = Fake(plans={"bucket": _changed()})
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status == drift.FOUND
    assert fake.metrics == {"Differences": 1, "Ran": 1}
    # The report names the address with its key hidden, the action and the attribute's
    # name, and never a value.
    assert "  aws_iam_role.each[…] | update | max_session_duration" in fake.report
    assert not [line for line in fake.report if SECRET_VALUE in line or "7200" in line]


def test_a_difference_in_a_root_an_unfinished_apply_is_still_to_apply_pages_no_one(
    tmp_path,
) -> None:
    fake = Fake(plans={"paper": _changed()}, unfinished_apply="tofu apply (paper)")
    outcome = _check("paper", fake, tmp_path)
    assert outcome.status == drift.PASS
    assert fake.metrics == {"Differences": 0, "Ran": 1}
    assert any("while an apply is in flight" in line for line in fake.report)


def test_an_unfinished_paper_vm_apply_holds_back_paper_vm_alone(tmp_path) -> None:
    changed = {r: _changed() for r in ("bootstrap", "bucket", "paper", "paper-vm")}
    fake = Fake(plans=changed, unfinished_apply="tofu apply (paper VM)")
    outcome = _check("paper", fake, tmp_path)
    assert outcome.status == drift.FOUND
    assert fake.metrics == {"Differences": 3, "Ran": 1}
    assert "paper-vm: 1 changes, 0 versions off, while an apply is in flight" in fake.report
    assert "bootstrap: 1 changes, 0 versions off" in fake.report


def test_an_unfinished_run_is_found_in_every_unfinished_status() -> None:
    asked = []

    def call(args, env):
        if args[2].endswith("/jobs?per_page=100"):
            return drift.Done(0, json.dumps({"jobs": []}), "")
        status = re.search(r"status=(\w+)", args[2]).group(1)
        asked.append(status)
        # A run waiting days for approval sits past any page of the newest runs.
        runs = [{"id": 7, "status": status, "event": "push"}] if status == "waiting" else []
        return drift.Done(0, json.dumps({"workflow_runs": runs}), "")

    assert drift.applying("paper", call) == {"paper", "paper-vm"}
    assert sorted(asked) == sorted(drift.UNFINISHED)
    assert set(drift.UNFINISHED) == {"in_progress", "queued", "waiting", "requested", "pending"}


def test_another_environments_unfinished_apply_holds_nothing_back(tmp_path) -> None:
    fake = Fake(plans={"paper": _changed()}, unfinished_apply="tofu apply (shadow)")
    assert _check("paper", fake, tmp_path).status == drift.FOUND
    assert fake.metrics["Differences"] == 1


def test_an_apply_job_not_yet_started_counts_as_in_flight() -> None:
    def call(args, env):
        if args[2].endswith("/jobs?per_page=100"):
            return drift.Done(
                0, json.dumps({"jobs": [{"name": "tofu validate", "status": "completed"}]}), ""
            )
        runs = [{"id": 7, "status": "queued", "event": "push"}]
        return drift.Done(0, json.dumps({"workflow_runs": runs}), "")

    assert drift.applying("test", call) == {"test"}


def test_an_unfinished_pull_requests_run_is_no_apply() -> None:
    def call(args, env):
        if args[2].endswith("/jobs?per_page=100"):
            raise AssertionError("a pull request's run applies nothing")
        runs = [{"id": 7, "status": "in_progress", "event": "pull_request"}]
        return drift.Done(0, json.dumps({"workflow_runs": runs}), "")

    assert drift.applying("test", call) == set()


def test_a_roots_lock_file_counts_as_an_apply_of_that_root_alone(tmp_path) -> None:
    fake = Fake(plans={"bucket": _changed(), "shadow": _changed()}, locked=["bucket"])
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status == drift.FOUND
    assert fake.metrics == {"Differences": 1, "Ran": 1}


def test_a_lock_is_stale_one_minute_past_lock_age_and_not_one_minute_before(tmp_path) -> None:
    now, minute = datetime.now(UTC), timedelta(minutes=1)
    young = (now - drift.LOCK_AGE + minute).isoformat()
    old = (now - drift.LOCK_AGE - minute).isoformat()
    fake = Fake(
        plans={"bucket": _changed(), "bootstrap": _changed()},
        lock_times={"bucket": young, "bootstrap": old},
    )
    outcome = _check("shadow", fake, tmp_path)
    # The young lock holds back the bucket's difference. The old one holds back nothing and
    # counts as one more difference beside the bootstrap's own.
    assert fake.metrics == {"Differences": 2, "Ran": 1}
    assert outcome.status == drift.FOUND
    assert [line for line in fake.report if "locked since" in line][0].startswith("  bootstrap:")


def test_a_failed_read_of_the_host_files_history_is_no_result(tmp_path) -> None:
    fake = Fake(fail={"-1": f"fatal: not a git repository {SECRET_VALUE}"})
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status == drift.NO_RESULT
    assert (
        outcome.summary == "no result: compared 0 of 3 roots. "
        "no commit changed shadow's host files in this checkout's history"
    )
    at = fake.report.index(
        "No result: no commit changed shadow's host files in this checkout's history"
    )
    assert fake.report[at + 1] == f"  fatal: not a git repository {SECRET_VALUE}"


@pytest.mark.parametrize("when", ["not a time", "2026-01-01T10:00:00", 7])
def test_a_lock_whose_time_cannot_be_read_is_no_result(when, tmp_path) -> None:
    fake = Fake(lock_times={"bucket": when})
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    assert outcome.summary == (
        "no result: compared 1 of 3 roots. bucket: its lock's age could not be read"
    )
    # The lock's own text follows, so the report says what could not be read.
    assert any(str(when) in line for line in fake.report if line.startswith("  "))


def _assert_traceback_follows(report: list[str], start: str, error: str) -> None:
    """The report holds the traceback right after its no-result line, ending on the error."""
    at = next(i for i, line in enumerate(report) if line.startswith(f"No result: {start}"))
    after = report[at + 1 :]
    assert after[0] == "  Traceback (most recent call last):"
    end = next(i for i, line in enumerate(after) if f"{error}:" in line)
    assert 0 < end < 40
    assert all(line.startswith("  ") for line in after[: end + 1])


def _garbled(fake: Fake, verb: str, answer: str):
    """The fake, but answering `answer` to every call whose arguments hold `verb`."""

    def call(args, env):
        done = fake(args, env)
        return drift.Done(0, answer, "") if verb in args else done

    return call


# Each answer is one a tool could give that is not the shape the check reads, by the
# error it raises: output that is not JSON, a list for an object, an object missing a key.
@pytest.mark.parametrize(
    ("verb", "answer", "root", "error"),
    [
        ("show", "not json", "bootstrap", "JSONDecodeError"),
        ("show", "[]", "bootstrap", "AttributeError"),
        ("output", "{}", "shadow", "KeyError"),
        ("output", "[]", "shadow", "TypeError"),
    ],
)
def test_an_answer_that_cannot_be_read_is_no_result(verb, answer, root, error, tmp_path) -> None:
    fake = Fake()
    outcome = drift.check("shadow", GIVEN, tmp_path, _garbled(fake, verb, answer))
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    compared = drift.ROOTS["shadow"].index(next(r for r in drift.ROOTS["shadow"] if r.name == root))
    assert outcome.summary == (
        f"no result: compared {compared} of 3 roots. "
        f"{root}: a tool's answer could not be read, {error}"
    )
    assert f"No result: {root}: a tool's answer could not be read, {error}" in fake.report
    _assert_traceback_follows(fake.report, f"{root}: a tool's answer", error)


@pytest.mark.parametrize("verb", ["create-log-stream", "put-log-events", "put-metric-data"])
def test_a_report_or_metric_answer_that_cannot_be_read_is_no_result(verb, tmp_path) -> None:
    fake = Fake()
    outcome = drift.check("test", GIVEN, tmp_path, _garbled(fake, verb, "<html>"))
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    assert outcome.summary == (
        "no result: a report or metric call answered, "
        "but its answer could not be read, JSONDecodeError"
    )


def test_a_difference_is_counted_though_the_report_cannot_be_written(tmp_path) -> None:
    fake = Fake(plans={"test": _changed()})
    outcome = drift.check("test", GIVEN, tmp_path, _garbled(fake, "put-log-events", "<html>"))
    assert outcome.status == drift.NO_RESULT
    assert fake.metrics == {"Differences": 1}


def test_a_failure_keeps_the_last_40_lines_of_what_the_tool_printed() -> None:
    printed = "\n".join(f"line {n}" for n in range(50))
    assert drift.tail(printed) == [f"  line {n}" for n in range(10, 50)]
    assert drift.tail("one line") == ["  one line"]


def test_a_traceback_longer_than_40_lines_keeps_its_last_40(monkeypatch, tmp_path) -> None:
    # An error whose message runs to 50 lines makes a traceback longer than the cut.
    message = "\n".join(f"line {n}" for n in range(50))

    def unreadable(*args, **kwargs):
        raise ValueError(message)

    monkeypatch.setattr(drift, "rows", unreadable)
    fake = Fake()
    drift.check("test", GIVEN, tmp_path, fake)
    at = next(i for i, line in enumerate(fake.report) if line.startswith("No result:"))
    assert fake.report[at + 1 :] == [f"  line {n}" for n in range(10, 50)]


def test_the_page_names_the_lock_age_the_check_uses() -> None:
    assert drift.LOCK_AGE == timedelta(hours=3)
    assert (
        "any lock older than three hours"
        in (ROOT / "infra" / "modules" / "drift" / "main.tf").read_text()
    )


def test_a_lock_older_than_any_apply_is_a_difference(tmp_path) -> None:
    fake = Fake(plans={"bucket": _changed()}, stale=["bucket"])
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status == drift.FOUND
    assert fake.metrics == {"Differences": 2, "Ran": 1}
    assert (
        "  bucket: its state has been locked since 2026-01-01T10:00Z, "
        "by the lock bucket/terraform.tfstate.tflock of the root in infra/shadow/bucket"
    ) in fake.report


@pytest.mark.parametrize(
    ("verb", "error", "summary"),
    [
        (
            "init",
            "Error: AccessDenied",
            "compared 0 of 3 roots. bootstrap: tofu init failed, AccessDenied",
        ),
        (
            "show",
            "Error: Throttling",
            "compared 0 of 3 roots. bootstrap: tofu show failed, Throttling",
        ),
        (
            "head-object",
            "An error occurred (403) when calling HeadObject: Forbidden",
            "compared 0 of 3 roots. bootstrap: whether its state is locked could not be read, "
            "no error code",
        ),
        (
            "jobs",
            "HTTP 403 (AccessDenied)",
            "compared 0 of 3 roots. the jobs of an unfinished run of infra.yml could not be "
            "read, AccessDenied",
        ),
        (
            "output",
            "An error occurred (AccessDenied)",
            "compared 2 of 3 roots. shadow: the VM's output could not be read, AccessDenied",
        ),
        (
            "describe-auto-scaling-groups",
            "An error occurred (AccessDenied)",
            "compared 2 of 3 roots. aws autoscaling describe-auto-scaling-groups failed, "
            "AccessDenied",
        ),
        (
            "create-log-stream",
            "An error occurred (AccessDeniedException)",
            "the report or a metric could not be written, aws logs create-log-stream failed, "
            "AccessDeniedException",
        ),
        (
            "put-log-events",
            "An error occurred (AccessDeniedException)",
            "the report or a metric could not be written, aws logs put-log-events failed, "
            "AccessDeniedException",
        ),
        (
            "put-metric-data",
            "An error occurred (AccessDenied)",
            "the report or a metric could not be written, aws cloudwatch put-metric-data "
            "failed, AccessDenied",
        ),
    ],
)
def test_a_failed_call_is_no_result_and_sends_no_ran(verb, error, summary, tmp_path) -> None:
    # The error quotes an account, an ARN and a value, which reach the report alone.
    leak = f" arn:aws:iam::123456789012:role/ExampleDenied {SECRET_VALUE}"
    fake = Fake(fail={verb: error + leak}, unfinished_apply="tofu apply (shadow)")
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    assert outcome.summary == f"no result: {summary}"
    assert not [v for v in GIVEN.values() if v in outcome.summary]
    assert "123456789012" not in outcome.summary
    assert SECRET_VALUE not in outcome.summary
    # The tool's own error reaches the account's report, where the report could be written.
    written = verb not in {"create-log-stream", "put-log-events", "put-metric-data"}
    assert any(SECRET_VALUE in line for line in fake.report) is written


def test_a_partial_run_still_sends_the_differences_it_found(tmp_path) -> None:
    fake = Fake(plans={"bootstrap": _changed()}, failing=["paper"])
    assert _check("paper", fake, tmp_path).status == drift.NO_RESULT
    assert fake.metrics == {"Differences": 1}


@pytest.mark.parametrize("failing", ["bootstrap", "bucket", "paper", "paper-vm"])
def test_a_root_that_could_not_be_compared_sends_no_ran(failing, tmp_path) -> None:
    fake = Fake(failing=[failing])
    outcome = _check("paper", fake, tmp_path)
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    at = [r.name for r in drift.ROOTS["paper"]].index(failing)
    assert outcome.summary == (
        f"no result: compared {at} of 4 roots. {failing}: tofu plan failed, AccessDenied"
    )
    # What the tool printed reaches the report in the account, never the summary.
    assert SECRET_VALUE not in outcome.summary
    assert any(SECRET_VALUE in line for line in fake.report)


def test_a_failed_read_of_githubs_runs_is_no_result(tmp_path) -> None:
    fake = Fake(github_fails=True)
    outcome = _check("test", fake, tmp_path)
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    assert not [a for a, _ in fake.calls if a[0] == "tofu"]
    # GitHub's own error follows the no-result line in the account's report.
    at = fake.report.index(next(line for line in fake.report if line.startswith("No result:")))
    assert fake.report[at + 1] == "  HTTP 401: Bad credentials (AuthorizationDenied)"


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ("<html>", "JSONDecodeError"),
        ("[]", "AttributeError"),
        ('{"workflow_runs": [{}]}', "KeyError"),
    ],
)
def test_an_answer_from_github_that_cannot_be_read_is_no_result(answer, error, tmp_path) -> None:
    fake = Fake()
    outcome = drift.check("test", GIVEN, tmp_path, _garbled(fake, "api", answer))
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    assert outcome.summary == (
        "no result: compared 0 of 2 roots. "
        "GitHub's answer on the runs of infra.yml could not be read"
    )
    _assert_traceback_follows(fake.report, "GitHub's answer", error)


@pytest.mark.parametrize("missing", sorted(drift.INPUTS))
def test_a_missing_input_is_no_result(missing, tmp_path) -> None:
    given = {**GIVEN, missing: ""}
    fake = Fake()
    outcome = _check("shadow", fake, tmp_path, given)
    assert outcome.status == drift.NO_RESULT
    assert "Ran" not in fake.metrics
    assert missing in outcome.summary


def test_each_roots_inputs_reach_its_plan_alone(tmp_path) -> None:
    fake = Fake()
    _check("shadow", fake, tmp_path)
    plans = {a[1]: env for a, env in fake.calls if a[0] == "tofu" and a[2] == "plan"}
    assert plans["-chdir=infra/shadow/bucket"] == {
        "TF_VAR_promotion_principal_arns": GIVEN["PROMOTION_PRINCIPAL_ARNS"]
    }
    assert plans["-chdir=infra/shadow"] == {
        "TF_VAR_push_destination_arn": GIVEN["PUSH_DESTINATION_ARN"],
        "TF_VAR_lake_bucket": GIVEN["LAKE_BUCKET"],
        "TF_VAR_host_commit": "a" * 40,
    }


@pytest.mark.parametrize(
    ("versions", "off"),
    [
        ({"named": "2"}, "the VM group names launch template version 2, not 3"),
        ({"running": "2"}, "a VM runs launch template version 2, not 3"),
        ({"held": "4"}, "the launch template's newest version is 4, the code's 3"),
        ({"gone": "yes"}, "the VM group or its launch template is gone"),
    ],
)
def test_a_vm_group_or_vm_off_the_codes_version_is_a_difference(versions, off, tmp_path) -> None:
    fake = Fake(vm=versions)
    assert _check("shadow", fake, tmp_path).status == drift.FOUND
    assert fake.metrics == {"Differences": 1, "Ran": 1}
    assert f"  shadow: {off}" in fake.report


@pytest.mark.parametrize(
    ("status", "code"), [(drift.PASS, 0), (drift.FOUND, 0), (drift.NO_RESULT, 2)]
)
def test_the_job_fails_only_on_no_result(status, code, monkeypatch, tmp_path) -> None:
    # A found difference pages through its alarm, so the job stays green and GitHub sends no
    # mail every 15 minutes. A run with no result fails, which the silent page points to.
    monkeypatch.setattr(drift, "check", lambda *_: drift.Outcome(status, "the summary"))
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    assert drift.main(["test"]) == code
    assert (tmp_path / "summary").read_text() == "Drift check of test: the summary\n"


def test_the_summary_names_no_address_and_no_value(tmp_path) -> None:
    fake = Fake(plans={"shadow": _changed()})
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.summary == "differences: 1 found in 3 roots, outside an apply"


@pytest.mark.parametrize(
    "message",
    [
        "An error occurred (AccessDenied) when calling the GetObject operation",
        "Error: reading S3 Bucket (example-state): operation error S3: HeadBucket, AccessDenied",
        "api error ExpiredToken: The security token included in the request is expired",
    ],
)
def test_the_error_code_names_the_code_alone(message: str) -> None:
    found = drift.code(message)
    assert re.fullmatch(r"[A-Z][A-Za-z]+", found)
    assert found in message


@pytest.mark.parametrize(
    "message",
    [
        "arn:aws:iam::123456789012:role/OrganizationAccountAccessRole",
        "arn:aws:iam::123456789012:role/ExampleDenied",
        "the role example-ThrottlingException is missing",
        "bucket example-state-123456789012 not found",
        "Error: 123456789012",
    ],
)
def test_the_error_code_never_takes_an_account_or_a_name(message: str) -> None:
    assert drift.code(message) == "no error code"


def test_the_github_token_reaches_gh_alone(monkeypatch) -> None:
    seen = {}

    def fake_run(args, **kwargs):
        seen[args[0]] = kwargs["env"]
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setenv("GH_TOKEN", "token")
    monkeypatch.setattr(drift.subprocess, "run", fake_run)
    drift.run(["gh", "api", "x"])
    drift.run(["tofu", "plan"], {"TF_VAR_a": "b"})
    drift.run(["aws", "s3api", "head-object"])
    assert seen["gh"]["GH_TOKEN"] == "token"
    assert "GH_TOKEN" not in seen["tofu"] and "GH_TOKEN" not in seen["aws"]
    assert seen["tofu"]["TF_VAR_a"] == "b"


# The data bucket admits the drift role to its settings and to no object, and the drift
# role's own policy asks for the same reads and refuses every object of the bucket.
BUCKET_POLICIES = {
    "test": ROOT / "infra/test/tests/test-bucket-policy.json",
    "shadow": ROOT / "infra/shadow/bucket/tests/shadow-bucket-policy.json",
    "paper": ROOT / "infra/paper/bucket/tests/paper-bucket-policy.json",
}
DRIFT_POLICIES = {
    "test": TEST_PINNED,
    **{e: PINNED / e / "drift.json" for e in ("shadow", "paper")},
}


def _reads() -> list[str]:
    text = (ROOT / "infra/modules/bucket/main.tf").read_text()
    block = re.search(r"configuration_reads = \[(.*?)\]", text, re.S)
    assert block is not None
    return re.findall(r'"([^"]+)"', block.group(1))


@pytest.mark.parametrize("environment", sorted(BUCKET_POLICIES))
def test_each_data_bucket_admits_its_drift_role_to_the_settings_reads_alone(environment) -> None:
    statements = json.loads(BUCKET_POLICIES[environment].read_text())["Statement"]
    role = f"arn:aws:iam::000000000000:role/ithildin-{environment}-drift"
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    unlisted = [s for s in statements if s["Sid"] == "RefuseUnlistedPrincipals"][0]
    assert role in unlisted["Condition"]["StringNotLike"]["aws:PrincipalArn"]
    (refusal,) = [
        s for s in statements if s["Sid"] == "RefuseConfigurationReadersAllButTheSettingsReads"
    ]
    assert refusal["Effect"] == "Deny"
    assert refusal["NotAction"] == _reads()
    assert refusal["Resource"] == [bucket, f"{bucket}/*"]
    assert refusal["Condition"] == {"ArnLike": {"aws:PrincipalArn": [role]}}
    # No action the reader keeps reads, writes or lists the versions of an object.
    assert not [
        a
        for a in refusal["NotAction"]
        if "Object" in a and a != "s3:GetBucketObjectLockConfiguration"
    ]
    # No other statement allows the drift role anything.
    assert not [s for s in statements if s["Effect"] == "Allow" and role in json.dumps(s)]


@pytest.mark.parametrize("environment", sorted(DRIFT_POLICIES))
def test_the_drift_role_writes_its_report_and_its_metrics_alone(environment) -> None:
    writes = {"logs:CreateLogStream", "logs:PutLogEvents", "cloudwatch:PutMetricData"}
    policy = json.loads(DRIFT_POLICIES[environment].read_text())
    for statement in policy["Statement"]:
        if statement["Effect"] != "Allow":
            continue
        for action in statement["Action"]:
            verb = action.split(":")[1]
            assert action in writes or re.match(r"(Get|List|Describe|View)", verb), action


def test_setup_repo_makes_each_environment_a_drift_job_runs_in() -> None:
    script = (ROOT / "scripts" / "setup-repo.sh").read_text()
    for job in WORKFLOW["jobs"].values():
        assert re.search(rf"^limit_environment_to_main {job['environment']}$", script, re.M), job


@pytest.mark.parametrize("environment", sorted(DRIFT_POLICIES))
def test_the_drift_role_reads_the_data_buckets_settings_and_refuses_its_objects(
    environment,
) -> None:
    statements = {
        s["Sid"]: s for s in json.loads(DRIFT_POLICIES[environment].read_text())["Statement"]
    }
    bucket = f"arn:aws:s3:::ithildin-runtime-{environment}"
    settings = statements["ReadTheStateAndDataBucketsSettings"]
    assert settings["Action"] == _reads()
    assert bucket in settings["Resource"]
    assert statements["RefuseTheDataBucketsObjects"] == {
        "Sid": "RefuseTheDataBucketsObjects",
        "Effect": "Deny",
        "Action": ["s3:*"],
        "Resource": [f"{bucket}/*"],
    }
    # No allow names an object of the data bucket.
    allowed = [
        r for s in statements.values() if s["Effect"] == "Allow" for r in s.get("Resource", [])
    ]
    assert not [r for r in allowed if r.startswith(f"{bucket}/")]


# The drift role can read every resource a bootstrap declares. A plan refreshes each resource
# in the state, so one refused read leaves the whole run with no result, as two log groups
# added without their grant did on #801. Each pinned policy is the one tofu test holds the
# module to, and tests/test_shadow_bootstrap.py's evaluator says what it allows.
BOOTSTRAPS = {e: ROOT / "infra" / e / "bootstrap" for e in ("test", "shadow", "paper")}
BLOCK = re.compile(r'^(resource|data) "(\w+)" "(\w+)" \{(?:\}|\n(.*?)^\})', re.M | re.S)
MODULE_CALL = re.compile(r'^module "\w+" \{\n(.*?)^\}', re.M | re.S)
IAM = "arn:aws:iam::000000000000"
HERE = "us-east-1:000000000000"


class Kind(NamedTuple):
    """How a plan reads one type of resource: the attribute that names it, the ARN its reads
    name, and the calls the AWS provider makes to refresh it."""

    named_by: str
    arn: str
    reads: tuple[str, ...]


KINDS = {
    "aws_budgets_budget": Kind(
        "name",
        "arn:aws:budgets::000000000000:budget/{}",
        ("budgets:ViewBudget", "budgets:ListTagsForResource"),
    ),
    "aws_cloudwatch_event_rule": Kind(
        "name",
        f"arn:aws:events:{HERE}:rule/{{}}",
        ("events:DescribeRule", "events:ListTagsForResource"),
    ),
    "aws_cloudwatch_log_group": Kind(
        "name",
        f"arn:aws:logs:{HERE}:log-group:{{}}",
        ("logs:DescribeLogGroups", "logs:ListTagsForResource"),
    ),
    "aws_cloudwatch_metric_alarm": Kind(
        "alarm_name",
        f"arn:aws:cloudwatch:{HERE}:alarm:{{}}",
        ("cloudwatch:DescribeAlarms", "cloudwatch:ListTagsForResource"),
    ),
    "aws_iam_instance_profile": Kind(
        "name", f"{IAM}:instance-profile/{{}}", ("iam:GetInstanceProfile",)
    ),
    "aws_iam_openid_connect_provider": Kind(
        "url", f"{IAM}:oidc-provider/{{}}", ("iam:GetOpenIDConnectProvider",)
    ),
    "aws_iam_policy": Kind("name", f"{IAM}:policy/{{}}", ("iam:GetPolicy", "iam:GetPolicyVersion")),
    "aws_iam_role": Kind(
        "name",
        f"{IAM}:role/{{}}",
        (
            "iam:GetRole",
            "iam:ListRolePolicies",
            "iam:GetRolePolicy",
            "iam:ListAttachedRolePolicies",
        ),
    ),
    "aws_iam_service_linked_role": Kind(
        "aws_service_name", f"{IAM}:role/aws-service-role/{{}}/AWSServiceRole", ("iam:GetRole",)
    ),
    "aws_s3_bucket": Kind(
        "bucket",
        "arn:aws:s3:::{}",
        (
            "s3:ListBucket",
            "s3:GetBucketAcl",
            "s3:GetBucketCORS",
            "s3:GetBucketWebsite",
            "s3:GetBucketVersioning",
            "s3:GetAccelerateConfiguration",
            "s3:GetBucketRequestPayment",
            "s3:GetBucketLogging",
            "s3:GetLifecycleConfiguration",
            "s3:GetReplicationConfiguration",
            "s3:GetEncryptionConfiguration",
            "s3:GetBucketObjectLockConfiguration",
            "s3:GetBucketTagging",
            "s3:GetBucketPolicy",
        ),
    ),
    "aws_sns_topic": Kind(
        "name",
        f"arn:aws:sns:{HERE}:{{}}",
        ("sns:GetTopicAttributes", "sns:ListTagsForResource"),
    ),
    "aws_sqs_queue": Kind(
        "name", f"arn:aws:sqs:{HERE}:{{}}", ("sqs:GetQueueAttributes", "sqs:ListQueueTags")
    ),
    "aws_ssm_parameter": Kind(
        "name",
        f"arn:aws:ssm:{HERE}:parameter{{}}",
        ("ssm:GetParameter", "ssm:DescribeParameters", "ssm:ListTagsForResource"),
    ),
}


class Setting(NamedTuple):
    """A resource that is a setting of another, which a plan reads through the one it sits on:
    that one's type, the attribute that names it, and the call."""

    on: str
    named_by: str
    read: str


SETTINGS_OF = {
    "aws_cloudwatch_event_target": Setting(
        "aws_cloudwatch_event_rule", "rule", "events:ListTargetsByRule"
    ),
    "aws_iam_role_policies_exclusive": Setting("aws_iam_role", "role_name", "iam:ListRolePolicies"),
    "aws_iam_role_policy": Setting("aws_iam_role", "role", "iam:GetRolePolicy"),
    "aws_iam_role_policy_attachments_exclusive": Setting(
        "aws_iam_role", "role_name", "iam:ListAttachedRolePolicies"
    ),
    "aws_s3_bucket_policy": Setting("aws_s3_bucket", "bucket", "s3:GetBucketPolicy"),
    "aws_s3_bucket_versioning": Setting("aws_s3_bucket", "bucket", "s3:GetBucketVersioning"),
    "aws_sns_topic_policy": Setting("aws_sns_topic", "arn", "sns:GetTopicAttributes"),
    "aws_sqs_queue_policy": Setting("aws_sqs_queue", "queue_url", "sqs:GetQueueAttributes"),
}

# The data sources a plan reads with no grant. STS answers the caller's own identity to any
# principal. Any other data source may make calls its resource does not, as `aws_sns_topic`
# lists every topic to find one by name, so it fails here until this test reads its calls.
READ_BY_ANYONE = {"aws_caller_identity"}

# Each of these can move a resource off the ARN that KINDS gives it.
MOVES_THE_ARN = ("event_bus_name", "path", "provider", "region")


class Declared(NamedTuple):
    kind: str
    address: str
    name: str


def _set_at(body: str, key: str) -> str | None:
    """The one-line value a block sets `key` to at its own level, as `tofu fmt` lays it out."""
    found = re.search(rf"^  {key}\s*=\s*(.+)$", body, re.M)
    return found.group(1) if found else None


def _value(expression: str, text: str, given: Mapping[str, str]) -> str:
    """A name's literal, through the module's locals and its caller's values. Each key of a
    `for_each` reads as `each`. Anything else fails, so no name is skipped."""
    expression = expression.strip()
    if re.fullmatch(r'"[^"]*"', expression):
        return re.sub(
            r"\$\{([^{}]+)\}", lambda m: _value(m.group(1), text, given), expression[1:-1]
        )
    if expression == "each.key":
        return "each"
    scope, _, key = expression.partition(".")
    if scope == "var" and key in given:
        return given[key]
    if scope == "local":
        for block in re.findall(r"^locals \{\n(.*?)^\}", text, re.M | re.S):
            if (found := _set_at(block, key)) is not None:
                return _value(found, text, given)
    raise AssertionError(f"tests/test_drift.py cannot read the name {expression}")


def _declared(folder: Path, given: Mapping[str, str]) -> list[Declared]:
    """Every resource and data source a root declares, its modules' included."""
    text = _text(folder)
    blocks = BLOCK.findall(text)
    # A block the pattern passes over would go unchecked, so every one is counted.
    assert len(blocks) == len(re.findall(r'^\s*(?:resource|data)\s+"', text, re.M)), folder
    assert blocks, f"{folder} declares nothing"
    labels = {(kind, label) for word, kind, label, _ in blocks if word == "resource"}
    found = []
    for word, kind, label, body in blocks:
        assert word == "resource" or kind in READ_BY_ANYONE, (
            f"data.{kind}.{label} is a data source this test does not know. Add its type to "
            "READ_BY_ANYONE only where it needs no grant, or teach _refused its calls and "
            "admit it here."
        )
        moved = [key for key in MOVES_THE_ARN if _set_at(body, key) is not None]
        assert not moved, f"{kind}.{label} sets {moved}, which may move it off the ARN in KINDS"
        if kind in SETTINGS_OF:
            # local.inline_policies holds the module's own roles, as its tofu tests pin.
            on, named_by, _ = SETTINGS_OF[kind]
            sits_on = _set_at(body, named_by) or ""
            parent = re.fullmatch(rf"{on}\.(\w+)(?:\[[\w.\"-]+\])?\.\w+", sits_on)
            each = (sits_on, _set_at(body, "for_each"))
            own = each == ("each.value.role", "local.inline_policies")
            assert own or (parent and (on, parent[1]) in labels), (
                f"{kind}.{label} sits on {sits_on}, which this test cannot read as an {on} "
                "declared beside it"
            )
        named = KINDS[kind].named_by if kind in KINDS else None
        expression = _set_at(body, named) if named else None
        assert named is None or expression is not None, f"{kind}.{label} sets no {named}"
        name = _value(expression, text, given) if expression else ""
        found.append(Declared(kind, f"{folder.name}: {kind}.{label}", name))
    calls = MODULE_CALL.findall(text)
    assert len(calls) == len(re.findall(r'^\s*module\s+"', text, re.M)), folder
    for body in calls:
        source = re.fullmatch(r'"(\.\.?/[^"]+)"', _set_at(body, "source") or "")
        assert source, f"{folder} calls a module this test cannot follow"
        assert _set_at(body, "providers") is None, f"{folder} gives a module another provider"
        passed = {}
        for key in ("environment", "state_bucket"):
            if (expression := _set_at(body, key)) is not None:
                passed[key] = _value(expression, text, given)
        found += _declared((folder / source[1]).resolve(), passed)
    return found


def _refused(declared: Sequence[Declared], policies: Path) -> set[str]:
    """Each read a plan makes that the drift role's policy in `policies` does not allow."""
    refused = set()
    for item in declared:
        if item.kind in READ_BY_ANYONE:
            continue
        if item.kind in SETTINGS_OF:
            on, _, read = SETTINGS_OF[item.kind]
            calls = [(read, KINDS[on].arn.format(d.name)) for d in declared if d.kind == on]
        else:
            assert item.kind in KINDS, (
                f"{item.address} is a type this test does not know. Add to KINDS or SETTINGS_OF "
                "the calls a plan makes to read it. Where the role lacks one, grant it in "
                "infra/modules/drift/main.tf on that resource alone, and never a call that "
                "returns a secret or stored data."
            )
            arn = KINDS[item.kind].arn.format(item.name.removeprefix("https://"))
            calls = [(read, arn) for read in KINDS[item.kind].reads]
        refused |= {
            f"{item.address}: {action} on {arn}"
            for action, arn in calls
            if not allowed("drift", action, arn, folder=policies)
        }
    return refused


@pytest.mark.parametrize("environment", sorted(BOOTSTRAPS))
def test_the_drift_role_reads_every_resource_its_bootstrap_declares(environment) -> None:
    declared = _declared(BOOTSTRAPS[environment], {"state_bucket": "example-state"})
    assert _refused(declared, DRIFT_POLICIES[environment].parent) == set()
    # The walk reaches the modules and reads each name as the environment makes it.
    groups = {d.name for d in declared if d.kind == "aws_cloudwatch_log_group"}
    assert groups >= {f"/ithildin/{environment}/drift"} | (
        set()
        if environment == "test"
        else {f"/ithildin/{environment}/host", f"/aws/imagebuilder/ithildin-{environment}-vm"}
    )


NOW = datetime(2026, 12, 14, 20, tzinfo=UTC)


def _waited_call(runs: list[dict], jobs: dict[int, list[dict]], fails: bool = False):
    def call(args, env):
        if fails:
            return drift.Done(1, "", "HTTP 502")
        if args[2].endswith("/jobs?per_page=100"):
            ran = int(re.search(r"runs/(\d+)/jobs", args[2]).group(1))
            return drift.Done(0, json.dumps({"jobs": jobs.get(ran, [])}), "")
        assert "status=completed" in args[2]
        return drift.Done(0, json.dumps({"workflow_runs": runs}), "")

    return call


def _job(name: str, ended: datetime, wait: bool = True, conclusion: str = "success") -> dict:
    steps = [{"name": drift.WAIT_STEP, "conclusion": "success" if wait else "skipped"}]
    return {
        "name": name,
        "conclusion": conclusion,
        "completed_at": ended.isoformat().replace("+00:00", "Z"),
        "steps": steps,
    }


@pytest.mark.parametrize(
    ("ago", "held"),
    [(timedelta(hours=1), {"paper-vm"}), (drift.WAIT_HOLD, set())],
    ids=["within-the-hold", "past-the-hold"],
)
def test_a_root_whose_apply_waited_is_held_back_only_within_the_hold(ago, held) -> None:
    call = _waited_call(
        [{"id": 2, "event": "push"}],
        {2: [_job("tofu apply (paper VM)", NOW - ago), _job("tofu apply (paper)", NOW, False)]},
    )
    assert drift.waited("paper", call, NOW) == held
    assert drift.WAIT_HOLD == timedelta(hours=24)


def test_a_newer_run_that_applied_settles_an_older_wait_and_a_skipped_job_is_passed_over() -> None:
    call = _waited_call(
        [
            {"id": 3, "event": "push"},
            {"id": 2, "event": "workflow_dispatch"},
            {"id": 1, "event": "push"},
        ],
        {
            3: [_job("tofu apply (paper VM)", NOW, conclusion="skipped")],
            2: [_job("tofu apply (paper VM)", NOW, wait=False)],
            1: [_job("tofu apply (paper VM)", NOW)],
        },
    )
    assert drift.waited("paper", call, NOW) == set()
    skipped_only = _waited_call(
        [{"id": 3, "event": "push"}, {"id": 1, "event": "push"}],
        {
            3: [_job("tofu apply (paper VM)", NOW, conclusion="skipped")],
            1: [_job("tofu apply (paper VM)", NOW - timedelta(hours=2))],
        },
    )
    assert drift.waited("paper", skipped_only, NOW) == {"paper-vm"}


def test_a_pull_request_run_never_holds_a_root_back() -> None:
    call = _waited_call(
        [{"id": 2, "event": "pull_request"}], {2: [_job("tofu apply (shadow)", NOW)]}
    )
    assert drift.waited("shadow", call, NOW) == set()


def test_a_failed_read_of_the_finished_runs_is_no_result() -> None:
    with pytest.raises(drift.NoResult):
        drift.waited("shadow", _waited_call([], {}, fails=True), NOW)


def _waited_at(ago: timedelta):
    return lambda environment, call: {"shadow": datetime.now(UTC) - ago}


def test_a_waited_apply_pages_no_one_within_the_hold(tmp_path, monkeypatch) -> None:
    fake = Fake(plans={"shadow": _changed()})
    monkeypatch.setattr(drift, "waits", _waited_at(timedelta(hours=1)))
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status == drift.PASS
    assert fake.metrics == {"Differences": 0, "Ran": 1}
    assert any("waits for the next window between sessions" in line for line in fake.report)
    assert "shadow: 1 changes, 0 versions off, while its apply waits" in fake.report
    assert any("pages no one for 24 hours after it waited" in line for line in fake.report)


@pytest.mark.parametrize(
    ("fake_args", "found"),
    [({"stale": ["shadow"]}, 1), ({"vm": {"running": "2"}}, 1)],
    ids=["stale-lock", "vm-off-its-version"],
)
def test_a_stale_lock_or_a_vm_off_its_version_still_pages_while_an_apply_waits(
    fake_args, found, tmp_path, monkeypatch
) -> None:
    # A job that waited took no lock and rolled nothing out, so neither is its work.
    fake = Fake(plans={"shadow": _changed()}, **fake_args)
    monkeypatch.setattr(drift, "waits", _waited_at(timedelta(hours=1)))
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status != drift.PASS
    assert fake.metrics["Differences"] == found


def test_the_hold_ends_exactly_at_its_length() -> None:
    # check() and waited() both hold a root back through held_back, so this edge is theirs.
    assert drift.held_back(NOW - drift.WAIT_HOLD, NOW) is False
    assert drift.held_back(NOW - drift.WAIT_HOLD + timedelta(seconds=1), NOW) is True


def test_a_waited_root_that_is_also_in_flight_gets_no_line_about_the_wait(
    tmp_path, monkeypatch
) -> None:
    fake = Fake(plans={"shadow": _changed()}, unfinished_apply="tofu apply (shadow)")
    monkeypatch.setattr(drift, "waits", _waited_at(timedelta(hours=1)))
    _check("shadow", fake, tmp_path)
    assert not [line for line in fake.report if "waits for the next window" in line]


def test_past_the_hold_a_waited_apply_pages_and_says_it_waited(tmp_path, monkeypatch) -> None:
    fake = Fake(plans={"shadow": _changed()})
    monkeypatch.setattr(drift, "waits", _waited_at(drift.WAIT_HOLD + timedelta(minutes=1)))
    outcome = _check("shadow", fake, tmp_path)
    assert outcome.status != drift.PASS
    assert fake.metrics["Differences"] == 1
    assert any(
        line.startswith("An apply of shadow waited at") and "has not run since" in line
        for line in fake.report
    )
