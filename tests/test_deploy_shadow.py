"""The deploy of each merge to shadow, for #322: each refusal, a re-run, and the job.

scripts/deploy_shadow.py runs only on a push to `main`, with the deploy role, so no pull
request runs it. These drive it against a stand-in for gh and the AWS CLI that answers as
GitHub and S3 do, and read publish.yml's `deploy` job as text. They cannot show that the
role grants each call or that gh accepts each flag. The bootstrap's own tests hold the
role's grant against the keys in `core/keys.py`, which a case here holds the script to.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ithildinruntime.core import keys
from ithildinruntime.runtime.deployment import ENVIRONMENTS

ROOT = Path(__file__).resolve().parents[1]
REPO = "l3a0/ithildin-runtime"
COMMIT = "c" * 40
DIGEST = "sha256:" + "d" * 64
OTHER = "e" * 40


def _script() -> ModuleType:
    # The script imports wait_for_checks as its neighbour, as `python3 scripts/...` does.
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location(
            "deploy_shadow", ROOT / "scripts" / "deploy_shadow.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def _done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, out, err)


class Stand:
    """gh and the AWS CLI, answering as GitHub and S3 do for one merged commit at head."""

    def __init__(self) -> None:
        self.pulls = [
            {"number": 342, "merged_at": "2026-12-01T20:00:00Z", "base": {"ref": "main"},
             "merge_commit_sha": COMMIT},
        ]  # fmt: skip
        self.heads = [COMMIT]
        self.files = [{"filename": "src/ithildinruntime/core/keys.py"}]
        self.parents = [{"sha": OTHER}]
        self.blocked = _done(254, err="An error occurred (404) when calling the HeadObject")
        self.attested = 0
        self.put_record = _done()
        self.kept: dict | None = None
        self.put_pin = _done()
        self.calls: list[list[str]] = []
        self.written: dict[str, str] = {}
        # The confinement floor shadow's bucket holds, when S3 stored it, and the number the
        # commit's runtime/floor.py holds.
        self.floor: dict | None = {"format": 1, "floor": 2, "commit": OTHER}
        self.floor_stored = "2026-11-30T00:00:00+00:00"
        self.number = 2
        self.metrics: list[list[dict]] = []
        self.put_metric = _done()

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(command)
        if command[:2] == ["git", "show"]:
            assert command[2] == f"{COMMIT}:src/ithildinruntime/runtime/floor.py"
            return _done(out=f'"""The floor."""\n\nCONFINEMENT_FLOOR = {self.number}\n')
        if command[:3] == ["aws", "cloudwatch", "put-metric-data"]:
            self.metrics.append(json.loads(command[command.index("--metric-data") + 1]))
            return self.put_metric
        if command[:3] == ["aws", "s3api", "get-object"] and "release/floor.json" in command:
            if self.floor is None:
                return _done(254, err="An error occurred (NoSuchKey) when calling GetObject")
            Path(command[-1]).write_text(json.dumps(self.floor), encoding="utf-8")
            return _done(out=json.dumps({"LastModified": self.floor_stored}))
        if command[:3] == ["gh", "api", "--paginate"]:
            path = command[3]
            if path.endswith(f"/commits/{COMMIT}/pulls"):
                return _done(out=json.dumps(self.pulls))
            if path.endswith("/git/ref/heads/main"):
                head = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
                return _done(out=json.dumps({"object": {"sha": head}}))
            if path.endswith(f"/commits/{COMMIT}"):
                # Split over two pages, as gh --paginate prints a long commit.
                first = {"parents": self.parents, "files": self.files[:1]}
                second = {"parents": self.parents, "files": self.files[1:]}
                return _done(out=json.dumps(first) + "\n" + json.dumps(second))
        if command[:3] == ["gh", "attestation", "verify"]:
            return _done(self.attested)
        if command[:2] == ["aws", "s3api"]:
            key = command[command.index("--key") + 1]
            if command[2] == "head-object":
                return self.blocked
            if command[2] == "put-object":
                body = Path(command[command.index("--body") + 1]).read_text(encoding="utf-8")
                done = self.put_pin if key == keys.release_pin_key() else self.put_record
                if done.returncode == 0:
                    self.written[key] = body
                return done
            if command[2] == "get-object":
                if self.kept is None:
                    return _done(1, err="An error occurred (403)")
                Path(command[-3]).write_text(json.dumps(self.kept), encoding="utf-8")
                return _done()
        raise AssertionError(f"unexpected call {command}")


def _deploy(stand: Stand, read_apply=None, sleep=None) -> int:
    module = _script()
    return module.Deploy(
        REPO,
        COMMIT,
        DIGEST,
        "46728311370-1",
        run=stand,
        read_apply=read_apply or (lambda r, c: pytest.fail("no apply was due")),
        sleep=sleep or (lambda s: None),
        now=lambda: datetime(2026, 12, 1, 20, 30, tzinfo=UTC),
    )()


def test_a_merged_head_writes_its_record_then_the_pin(capsys) -> None:
    stand = Stand()
    assert _deploy(stand) == 0
    record = json.loads(stand.written[keys.deploy_record_key(DIGEST)])
    assert record == {
        "format": 1, "digest": DIGEST, "commit": COMMIT, "pull_request": 342,
        "run": "46728311370-1", "at": "2026-12-01T20:30:00Z",
    }  # fmt: skip
    # The pin holds the digest alone.
    assert json.loads(stand.written[keys.release_pin_key()]) == {"digest": DIGEST}
    puts = [c for c in stand.calls if c[:3] == ["aws", "s3api", "put-object"]]
    keys_put = [c[c.index("--key") + 1] for c in puts]
    assert keys_put == [keys.deploy_record_key(DIGEST), keys.release_pin_key()]
    # The record is created only where none exists, and the pin is a plain write.
    assert puts[0][puts[0].index("--if-none-match") + 1] == "*"
    assert "--if-none-match" not in puts[1]
    for call in [c for c in stand.calls if c[0] == "aws"]:
        assert call[call.index("--bucket") + 1] == ENVIRONMENTS["shadow"].bucket
    # Head and block each read twice, the second time after the attestation and before
    # the record, so a record names only a digest that passed every check.
    heads = [i for i, c in enumerate(stand.calls) if c[-1].endswith("/git/ref/heads/main")]
    blocks = [i for i, c in enumerate(stand.calls) if c[:3] == ["aws", "s3api", "head-object"]]
    (verify,) = [i for i, c in enumerate(stand.calls) if c[:3] == ["gh", "attestation", "verify"]]
    record_at = stand.calls.index(puts[0])
    assert len(heads) == 2 and verify < heads[1] < record_at
    assert len(blocks) == 2 and verify < blocks[1] < record_at
    out = capsys.readouterr().out
    assert "10 of 10 steps passed" in out


def test_the_attestation_is_checked_against_sign_yml_on_main_and_this_commit() -> None:
    stand = Stand()
    assert _deploy(stand) == 0
    (verify,) = [c for c in stand.calls if c[:3] == ["gh", "attestation", "verify"]]
    assert verify[3] == f"oci://ghcr.io/{REPO}@{DIGEST}"
    for flag, value in (
        ("--repo", REPO),
        ("--signer-workflow", f"{REPO}/.github/workflows/sign.yml"),
        ("--source-ref", "refs/heads/main"),
        ("--source-digest", COMMIT),
    ):
        assert verify[verify.index(flag) + 1] == value, flag


# The one line a refused step prints: its number, what it requires, and why it failed.
FAILED = re.compile(r"::error::step (\d+) of (\d+) failed\. It requires that (.+), but (.+)\.")


def _failed(out: str) -> tuple[int, str, str]:
    """The failed step's number, requirement and reason, held to the line's one form."""
    (line,) = [line for line in out.splitlines() if line.startswith("::error::step ")]
    found = FAILED.fullmatch(line)
    assert found, line
    number, total, needs, why = found.groups()
    names = [name for name, _ in _script().Deploy(REPO, COMMIT, DIGEST, "1-1").steps()]
    assert int(total) == len(names)
    # The requirement is the step's own name, as steps() writes it.
    assert needs == names[int(number) - 1], line
    # The count after it says how many steps before this one passed.
    assert f"\n{int(number) - 1} of {total} steps passed. " in out, out
    return int(number), needs, why


def _refuse(stand: Stand, said: str, capsys, left="Shadow keeps its earlier pin", **kw) -> None:
    assert _deploy(stand, **kw) == 1
    out = capsys.readouterr().out
    assert said in out, out
    assert left in out
    _failed(out)
    # Nothing a refused step comes before is written.
    assert keys.release_pin_key() not in stand.written


@pytest.mark.parametrize(
    "pulls",
    [
        [],
        # Open, or closed without merging.
        [{"number": 1, "merged_at": None, "base": {"ref": "main"}, "merge_commit_sha": COMMIT}],
        # Merged into another branch.
        [{"number": 1, "merged_at": "x", "base": {"ref": "dev"}, "merge_commit_sha": COMMIT}],
        # A pull request whose merge commit is another, which a commit on its branch has.
        [{"number": 1, "merged_at": "x", "base": {"ref": "main"}, "merge_commit_sha": OTHER}],
    ],
)
def test_a_commit_from_no_merged_pull_request_is_refused(capsys, pulls) -> None:
    stand = Stand()
    stand.pulls = pulls
    _refuse(stand, "no merged pull request's merge commit", capsys)
    assert not stand.written


def test_a_commit_that_is_not_the_head_is_refused(capsys) -> None:
    stand = Stand()
    stand.heads = [OTHER]
    _refuse(stand, "not main's head", capsys)
    assert not stand.written


def test_a_merge_during_the_deploy_stops_the_record_and_the_pin(capsys) -> None:
    """A run whose first head check passed before a newer merge writes no older pin."""
    stand = Stand()
    stand.heads = [COMMIT, OTHER]
    _refuse(stand, "step 6 of 10 failed. It requires that the commit is still main's head", capsys)
    assert not stand.written


def test_a_block_after_the_first_check_stops_the_record_and_the_pin(capsys) -> None:
    """A rollback's block written while a deploy runs stops that deploy before any write."""
    stand = Stand()
    answers = [stand.blocked, _done(0)]
    stand_call = stand.__call__

    def run(command):
        if command[:3] == ["aws", "s3api", "head-object"]:
            stand.calls.append(command)
            return answers.pop(0)
        return stand_call(command)

    assert _deploy(run) == 1
    out = capsys.readouterr().out
    assert _failed(out) == (
        7,
        "the digest is still not blocked",
        "the digest is blocked by a rollback's block record",
    )
    assert not stand.written


def test_a_failed_step_reads_as_one_sentence(capsys) -> None:
    """The line the rollback drill's re-run expects, whole, and the count after it."""
    stand = Stand()
    stand.blocked = _done(0)
    assert _deploy(stand) == 1
    lines = capsys.readouterr().out.splitlines()
    at = lines.index(
        "::error::step 4 of 10 failed. It requires that the digest is not blocked, "
        "but the digest is blocked by a rollback's block record."
    )
    assert lines[at + 1] == "3 of 10 steps passed. Shadow keeps its earlier pin."
    assert not any(line.startswith("::error::fail") for line in lines)


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (_done(0), "blocked by a rollback's block record"),
        (_done(254, err="An error occurred (403) when calling the HeadObject"), "never reads"),
        (_done(255, err="Could not connect to the endpoint URL"), "never reads"),
    ],
)
def test_a_blocked_digest_or_an_unread_block_is_refused(capsys, answer, said) -> None:
    stand = Stand()
    stand.blocked = answer
    _refuse(stand, said, capsys)
    assert not stand.written


def test_an_unattested_digest_is_refused(capsys) -> None:
    stand = Stand()
    stand.attested = 1
    _refuse(stand, "no attestation by .github/workflows/sign.yml", capsys)
    assert not stand.written


def test_a_re_run_reads_its_own_record_back_and_still_writes_the_pin(capsys) -> None:
    stand = Stand()
    stand.put_record = _done(254, err="An error occurred (PreconditionFailed) when calling")
    stand.kept = {"format": 1, "digest": DIGEST, "commit": COMMIT}
    assert _deploy(stand) == 0
    assert json.loads(stand.written[keys.release_pin_key()]) == {"digest": DIGEST}
    assert "names this digest" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("put", "kept", "said"),
    [
        (
            _done(254, err="An error occurred (AccessDenied)"),
            None,
            "the deploy record could not be created",
        ),
        (
            _done(254, err="An error occurred (PreconditionFailed)"),
            None,
            "the record already kept for this digest could not be read back",
        ),
        (
            _done(254, err="(PreconditionFailed)"),
            {"digest": "sha256:" + "f" * 64},
            "the record already kept for this digest names another digest",
        ),
        (
            _done(254, err="(PreconditionFailed)"),
            [],
            "the record already kept for this digest names another digest",
        ),
    ],
)
def test_a_record_that_cannot_be_created_or_read_back_stops_the_pin(
    capsys, put, kept, said
) -> None:
    stand = Stand()
    stand.put_record, stand.kept = put, kept
    assert _deploy(stand) == 1
    out = capsys.readouterr().out
    number, needs, why = _failed(out)
    assert (number, needs) == (9, "the deploy record exists")
    # The whole reason, so one that restates the requirement it contradicts fails.
    assert why == said
    assert keys.release_pin_key() not in stand.written


def test_a_pin_that_cannot_be_written_fails_the_run(capsys) -> None:
    stand = Stand()
    stand.put_pin = _done(254, err="An error occurred (AccessDenied)")
    _refuse(stand, "the pin write did not succeed", capsys, left="The pin may name either digest")


def _apply(name="tofu apply (shadow)", conclusion="success"):
    return [{"name": name, "status": "completed", "conclusion": conclusion}]


@pytest.mark.parametrize(
    "files",
    [
        [{"filename": "infra/shadow/routes.json"}],
        [{"filename": "README.md"}, {"filename": ".github/workflows/infra.yml"}],
        # A file moved out of infra/ changes what it applies too.
        [{"filename": "docs/x.tf", "previous_filename": "infra/shadow/x.tf"}],
    ],
)
def test_a_merge_that_changes_the_apply_waits_for_it_to_pass(files) -> None:
    stand, slept, reads = Stand(), [], []
    # No run yet, then the apply passed.
    answers = iter([None, _apply()])

    def read(repo, commit):
        reads.append((repo, commit))
        return next(answers)

    stand.files = files
    assert _deploy(stand, read_apply=read, sleep=slept.append) == 0
    assert reads == [(REPO, COMMIT)] * 2 and len(slept) == 1
    # The wait comes before every write.
    assert keys.release_pin_key() in stand.written


def test_a_failed_apply_stops_the_deploy(capsys) -> None:
    stand = Stand()
    stand.files = [{"filename": "infra/shadow/main.tf"}]
    _refuse(
        stand,
        "infra.yml's tofu apply (shadow) job for this push did not pass",
        capsys,
        read_apply=lambda r, c: _apply(conclusion="failure"),
    )
    assert not stand.written


def _wait_for_apply(monkeypatch, stand: Stand, read_apply) -> int:
    monkeypatch.setenv("RUN", "46728311370-1")
    return _script().main(
        ["--wait-for-apply", REPO, COMMIT, DIGEST],
        run=stand,
        read_apply=read_apply,
        sleep=lambda s: None,
    )


def test_the_wait_for_the_apply_makes_no_aws_call(monkeypatch, capsys) -> None:
    """The job runs this before it takes AWS credentials, so it must need none."""
    stand = Stand()
    stand.files = [{"filename": "infra/shadow/main.tf"}]
    answers = iter([None, _apply()])
    assert _wait_for_apply(monkeypatch, stand, lambda r, c: next(answers)) == 0
    assert [c[0] for c in stand.calls] == ["gh"] * len(stand.calls)
    assert not stand.written
    out = capsys.readouterr().out.splitlines()
    names = [name for name, _ in _script().Deploy(REPO, COMMIT, DIGEST, "1-1").steps()]
    assert out[-1] == f"3 of {len(names)} steps passed, before the job takes AWS credentials."
    assert [line for line in out if line.startswith("pass: ")] == [
        f"pass: {name}" for name in names[:3]
    ]


def test_a_failed_apply_fails_the_wait_before_any_credential(monkeypatch, capsys) -> None:
    stand = Stand()
    stand.files = [{"filename": "infra/shadow/main.tf"}]
    failed = _apply(conclusion="failure")
    assert _wait_for_apply(monkeypatch, stand, lambda r, c: failed) == 1
    number, _, _ = _failed(capsys.readouterr().out)
    assert number == 3
    assert [c[0] for c in stand.calls] == ["gh"] * len(stand.calls)


def test_a_markdown_file_under_infra_needs_no_apply() -> None:
    stand = Stand()
    stand.files = [{"filename": "infra/shadow/README.md"}]
    assert _deploy(stand) == 0


def test_a_commit_with_two_parents_is_refused(capsys) -> None:
    stand = Stand()
    stand.parents = [{"sha": OTHER}, {"sha": "a" * 40}]
    _refuse(stand, "more than one parent", capsys)


def test_the_paths_are_infra_yml_s_own() -> None:
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    assert tuple(infra[True]["push"]["paths"]) == _script().APPLY_PATHS
    apply = infra["jobs"]["apply-shadow"]
    assert apply["name"] == _script().APPLY_JOB


@pytest.mark.parametrize(
    ("path", "starts"),
    [
        ("infra/shadow/main.tf", True),
        ("infra/modules/routes/tests/a.tftest.hcl", True),
        ("infra/shadow/README.md", False),
        ("infra/README.md", False),
        (".github/workflows/infra.yml", True),
        (".github/workflows/publish.yml", False),
        ("docs/infra/x.tf", False),
        ("infra", False),
    ],
)
def test_the_filter_matches_github_s_glob(path: str, starts: bool) -> None:
    assert _script().starts_the_apply([path]) is starts


def test_the_script_s_keys_and_bucket_are_the_runtime_s() -> None:
    module = _script()
    assert module.BUCKET == ENVIRONMENTS["shadow"].bucket
    assert module.PIN_KEY == keys.release_pin_key()
    assert f"{module.DEPLOYS}/{DIGEST}.json" == keys.deploy_record_key(DIGEST)
    assert f"{module.BLOCKED}/{DIGEST}.json" == keys.blocked_record_key(DIGEST)


_NOT_A_DIGEST = "::error::The digest is not a sha256 digest. publish passed on none."


@pytest.mark.parametrize(
    ("argv", "env", "said"),
    [
        ([REPO, COMMIT, ""], {"RUN": "1-1"}, _NOT_A_DIGEST),
        ([REPO, COMMIT, "sha256:" + "d" * 63], {"RUN": "1-1"}, _NOT_A_DIGEST),
        (
            [REPO, "c" * 39, DIGEST],
            {"RUN": "1-1"},
            "::error::The commit is not a full commit hash.",
        ),
        ([REPO, COMMIT, DIGEST], {"RUN": ""}, "::error::RUN, the run's id and attempt, is empty."),
        (
            [REPO, COMMIT],
            {"RUN": "1-1"},
            "::error::Usage: deploy_shadow.py [--wait-for-apply] <owner/repo> <commit> <digest>",
        ),
    ],
)
def test_bad_arguments_are_refused_before_any_call(monkeypatch, capsys, argv, env, said) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    stand = Stand()
    assert _script().main(argv, run=stand) == 1
    # The whole line, which names no step, so it carries no step's "failed" form.
    assert capsys.readouterr().out.splitlines() == [said]
    assert stand.calls == []


LEAK = "arn:aws:iam::123456789012:role/x (AccessDenied)"


@pytest.mark.parametrize("where", ["blocked", "put_record", "kept", "put_pin", "gh", "apply"])
def test_nothing_the_clis_print_reaches_the_log(capsys, monkeypatch, where) -> None:
    """Each AWS call, a gh read and the apply's wait fail in turn, printing an account."""
    module = _script()
    stand = Stand()
    read_apply = None
    if where == "put_record":
        stand.put_record = _done(254, err=LEAK)
    elif where == "kept":
        stand.put_record = _done(254, err="(PreconditionFailed) " + LEAK)
    elif where in ("blocked", "put_pin"):
        setattr(stand, where, _done(254, err=LEAK))
    elif where == "gh":
        original = stand.__call__

        def failing(command):
            if command[:3] == ["gh", "api", "--paginate"]:
                return _done(1, err=LEAK)
            return original(command)

        stand = failing
    else:
        stand.files = [{"filename": "infra/shadow/main.tf"}]

        def api(path):
            raise module.wait_for_checks.Unreadable(LEAK)

        monkeypatch.setattr(module.wait_for_checks, "_api", api)
        read_apply = module._read_apply
    code = module.Deploy(
        REPO, COMMIT, DIGEST, "1-1", run=stand, read_apply=read_apply,
        sleep=lambda s: None, now=lambda: datetime(2026, 12, 1, tzinfo=UTC),
    )()  # fmt: skip
    assert code == 1
    assert "123456789012" not in capsys.readouterr().out


def test_the_deploy_reads_infra_yml_s_push_run_by_default(monkeypatch) -> None:
    module = _script()
    asked = []

    def api(path):
        asked.append(path)
        if "/actions/workflows/" in path:
            run = {"id": 9, "head_sha": COMMIT, "event": "push",
                   "path": ".github/workflows/infra.yml"}  # fmt: skip
            return [{"workflow_runs": [run]}]
        return [{"jobs": _apply()}]

    monkeypatch.setattr(module.wait_for_checks, "_api", api)
    stand = Stand()
    stand.files = [{"filename": "infra/shadow/main.tf"}]
    deploy = module.Deploy(REPO, COMMIT, DIGEST, "1-1", run=stand, sleep=lambda s: None)
    assert deploy() == 0
    assert asked[0].startswith(f"repos/{REPO}/actions/workflows/infra.yml/runs?head_sha={COMMIT}")


@pytest.mark.parametrize(
    ("answer", "said"),
    [(_done(1, err="HTTP 502"), "did not answer"), (_done(out="<html>"), "not JSON")],
)
def test_a_failed_or_garbled_read_of_github_refuses(capsys, answer, said) -> None:
    stand = Stand()
    original = stand.__call__

    def reads(command):
        if command[:3] == ["gh", "api", "--paginate"] and command[3].endswith("/pulls"):
            return answer
        return original(command)

    assert _deploy(reads) == 1
    assert said in capsys.readouterr().out
    assert not stand.written


def test_a_partly_printed_paginated_read_that_fails_refuses(capsys) -> None:
    """gh can print a page and then fail on the next, which must not read as the whole."""
    stand = Stand()
    stand.files = [{"filename": "src/a.py"}, {"filename": "infra/shadow/main.tf"}]
    original = stand.__call__

    def reads(command):
        done = original(command)
        if command[:3] == ["gh", "api", "--paginate"] and command[3].endswith(f"/{COMMIT}"):
            first = done.stdout.split("\n")[0]
            return _done(1, out=first, err="HTTP 502")
        return done

    assert _deploy(reads) == 1
    assert "did not answer" in capsys.readouterr().out
    assert not stand.written


@pytest.mark.parametrize("pattern", ["infra/?.tf", "infra/[ab].tf", "infra/a+.tf"])
def test_a_glob_character_this_does_not_read_is_refused(pattern: str) -> None:
    with pytest.raises(ValueError, match="does not read"):
        _script().starts_the_apply(["infra/a.tf"], (pattern,))


# -- the job --------------------------------------------------------------------------


def _job() -> dict:
    loaded = yaml.safe_load((ROOT / ".github" / "workflows" / "publish.yml").read_text())
    return loaded["jobs"]["deploy"]


def test_the_deploy_job_runs_after_publish_in_shadow_one_at_a_time() -> None:
    job = _job()
    assert job["needs"] == "publish"
    assert job["environment"] == "shadow"
    assert job["concurrency"] == {"group": "deploy-shadow", "cancel-in-progress": False}
    assert job["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    # Above infra.yml's apply ceiling, which the script may wait out.
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    assert job["timeout-minutes"] > infra["jobs"]["apply-shadow"]["timeout-minutes"]


def test_the_deploy_step_passes_the_digest_publish_attested_and_logs_out() -> None:
    steps = _job()["steps"]
    (deploy,) = [s for s in steps if "deploy_shadow.py" in s.get("run", "")
                 and "--wait-for-apply" not in s["run"]]  # fmt: skip
    assert deploy["env"]["DIGEST"] == "${{ needs.publish.outputs.digest }}"
    assert deploy["env"]["SHA"] == "${{ github.sha }}"
    assert deploy["env"]["REPO"] == "${{ github.repository }}"
    assert deploy["env"]["RUN"] == "${{ github.run_id }}-${{ github.run_attempt }}"
    assert 'python3 scripts/deploy_shadow.py "$REPO" "$SHA" "$DIGEST"' in deploy["run"]
    assert "if" not in deploy
    logout = steps[steps.index(deploy) + 1]
    assert logout["run"] == "docker logout ghcr.io" and logout["if"] == "always()"
    (role,) = [s for s in steps if "configure-aws-credentials" in s.get("uses", "")]
    assert role["with"]["role-to-assume"] == "${{ secrets.AWS_SHADOW_DEPLOY_ROLE_ARN }}"
    assert role["with"]["mask-aws-account-id"] is True
    assert steps.index(role) < steps.index(deploy)


def test_the_job_waits_for_the_apply_before_it_takes_aws_credentials() -> None:
    """The wait can outlast the deploy role's one-hour session, so it comes first."""
    steps = _job()["steps"]
    (wait,) = [s for s in steps if "--wait-for-apply" in s.get("run", "")]
    (role,) = [s for s in steps if "configure-aws-credentials" in s.get("uses", "")]
    assert steps.index(wait) < steps.index(role)
    assert wait["run"] == (
        'python3 scripts/deploy_shadow.py --wait-for-apply "$REPO" "$SHA" "$DIGEST"'
    )
    assert wait["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert not any("AWS" in key for key in wait["env"])
    # It always runs, and a failure fails the job, or the wait slides back under the role.
    assert "if" not in wait and "continue-on-error" not in wait
    (deploy,) = [s for s in steps if s.get("name") == "Deploy the attested digest to shadow"]
    for key in ("REPO", "SHA", "DIGEST", "RUN"):
        assert wait["env"][key] == deploy["env"][key], key
    assert wait["env"]["RUN"] == "${{ github.run_id }}-${{ github.run_attempt }}"


def test_the_deploy_role_trusts_this_file() -> None:
    variables = (ROOT / "infra" / "shadow" / "bootstrap" / "variables.tf").read_text()
    block = variables[variables.index('variable "deploy_workflow"') :].split("\n}", 1)[0]
    assert re.search(r'^\s*default\s*=\s*"publish.yml"$', block, flags=re.MULTILINE)
