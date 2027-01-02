"""Paper's promotion job, for #398: a promotion, each refusal, a re-run, and the job.

scripts/promote_paper.py runs only on promote.yml's schedule or the owner's dispatch on `main`,
with the promotion role, so no pull request runs it. These drive it over two folder stores
standing in for shadow's and paper's buckets, and one for gh, and write every record shadow's
runtime writes with the runtime's own types and encoder, so a renamed field fails here. One
records every call a promotion makes to either store, and holds each against the promotion role's
policy file and shadow's bucket's grant, so a step that starts a new read fails here rather than on
paper's first night.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    BOOK_DIFFERS,
    BUNDLE_PLAN_FORMAT,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    SAMPLE_FORMAT,
    SEND_STAGE,
    BlobHeader,
    BlobMissing,
    BlobRef,
    BundlePlan,
    DecisionResult,
    ExchangeTime,
    HaltRecord,
    KeyExists,
    Lease,
    Mode,
    OutputFile,
    Plan,
    PlanDecision,
    RunHalt,
    RunStop,
    SampleEnded,
    SampleOpened,
    StoreUnavailable,
    account_halt_key,
    account_lease_key,
    blocked_record_key,
    deploy_record_key,
    encode,
    encode_output,
    kill_switch_key,
    loss_stop_key,
    off_switch_key,
    output_key,
    override_key,
    plan_key,
    promotion_pause_key,
    promotion_record_key,
    release_pin_key,
    result_key,
    run_halt_key,
    run_stop_key,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
)
from ithildinruntime.core import keys as core_keys
from ithildinruntime.monitoring.replay import Compared, DecisionCompared, ReplayResult
from ithildinruntime.runtime import promotion
from ithildinruntime.runtime.deployment import stop_calendar, timer_calendar
from ithildinruntime.runtime.promotion import Reason, Refused
from ithildinruntime.runtime.sample import OpenSample

ROOT = Path(__file__).resolve().parents[1]
REPO = "l3a0/ithildin-runtime"
DIGEST = "sha256:" + "d" * 64
OLDER = "sha256:" + "0" * 64
COMMIT = "c" * 40
OPEN = OpenSample("chan-1", "it has opened and has not ended")
RUN = "2026-12-03"
AT = datetime(2026, 12, 3, 20, 40, tzinfo=UTC)
NOW = datetime(2026, 12, 4, 2, 0, tzinfo=UTC)
CONFIG = {"chan_bollinger": "a" * 64}


def _script() -> ModuleType:
    # The script imports its neighbours, as `python scripts/promote_paper.py` does.
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location(
            "promote_paper", ROOT / "scripts" / "promote_paper.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(ROOT / "scripts"))


SCRIPT = _script()


def _put(store: FolderStore, key: str, data: bytes) -> None:
    store.create(key, data, sha256_of(data))


def _header(stage: str, at: datetime, run: str = RUN, release: str = DIGEST) -> BlobHeader:
    return BlobHeader(
        format=1, deployment="shadow", run=run, stage=stage, kind="deterministic",
        decision_at=at, inputs={}, release=release, config_hashes=CONFIG,
    )  # fmt: skip


def write_session(
    shadow: FolderStore,
    run: str = RUN,
    at: datetime = AT,
    release: str = DIGEST,
    end: Compared = Compared.MATCHED,
    halted: bool = False,
    replay_release: str | None = None,
    replay_bytes: bytes | None = None,
    *,
    plan_release: str | None = None,
    earlier: tuple[datetime, ...] = (),
    no_decisions: bool = False,
    replay_sha: str | None = None,
    replay_halted: bool = False,
    halted_run: bool = False,
    lost_run: bool = False,
    no_replay: bool = False,
    no_plan: bool = False,
    bundle: str | None = None,
    sent: bool | None = None,
) -> None:
    """One finished shadow session, as shadow's runtime stores it.

    `halted_run` stores a run halt in place of the stop, as the supervisor does, and
    `lost_run` stores neither, as a machine lost mid-session leaves it. `no_replay`
    and `no_plan` leave the comparison's result, or the plan, unstored. `bundle` names the
    strategy bundle the plan ran on, and `sent` stores the send stage's result, halted where false.

    Its last decision is at `at`, with a data result and the comparison. `earlier` adds
    decisions before it with no result of their own.
    """
    decisions = () if no_decisions else (*earlier, at)
    plan = Plan(
        format=2, deployment="shadow", run=run, mode=Mode.SHADOW,
        release=plan_release or release,
        decisions=tuple(PlanDecision(t, ("chan_bollinger",)) for t in decisions), pings=(),
    )  # fmt: skip
    if bundle is not None:
        plan = BundlePlan(**vars(plan) | {"format": BUNDLE_PLAN_FORMAT, "bundle": bundle})
    if not no_plan:
        _put(shadow, plan_key("shadow", run), encode(plan))
    halt = HaltRecord(
        reason="a stage halted", cause=None, restart_records=(), found_outputs=(), unstored=()
    )
    data = DecisionResult(
        header=_header("data", at, run, release), outputs=(), halt=halt if halted else None
    )
    _put(shadow, result_key("shadow", run, at, "data"), encode(data))
    if sent is not None:
        send = DecisionResult(
            header=_header(SEND_STAGE, at, run, release), outputs=(), halt=None if sent else halt
        )
        _put(shadow, result_key("shadow", run, at, SEND_STAGE), encode(send))
    replay = ReplayResult(
        session=at.date(), release=replay_release or release, started_at=at, ended_at=at,
        seconds=1, replayed=1,
        decisions=tuple(DecisionCompared(t, end, "no difference") for t in (*earlier, at)),
    )  # fmt: skip
    file = encode_output(
        ReplayResult, OutputFile(_header(REPLAY_STAGE, at, run, release), (replay,), False)
    )
    key = output_key("shadow", run, at, REPLAY_STAGE, REPLAY_OUTPUT)
    stored = replay_bytes or file
    _put(shadow, key, stored)
    result = DecisionResult(
        header=_header(REPLAY_STAGE, at, run, release),
        outputs=(BlobRef(key, replay_sha or sha256_of(stored)),),
        halt=halt if replay_halted else None,
    )
    if not no_replay:
        _put(shadow, result_key("shadow", run, at, REPLAY_STAGE), encode(result))
    if halted_run:
        stopped = RunHalt(format=1, deployment="shadow", run=run, reason="x", halted_at=at)
        _put(shadow, run_halt_key("shadow", run), encode(stopped))
        return
    if lost_run:
        return
    stop = RunStop(
        format=1, deployment="shadow", run=run, release=release, stopped_at=at + timedelta(hours=1)
    )
    _put(shadow, run_stop_key("shadow", run), encode(stop))


def write_deploy(
    shadow: FolderStore, digest: str = DIGEST, commit: str = COMMIT, at: str | None = None
) -> None:
    """Shadow's deploy record, with OLDER deployed two days before DIGEST unless `at` says."""
    when = at or ("2026-12-01T20:00:00Z" if digest == OLDER else "2026-12-03T14:00:00Z")
    body = {
        "format": 1,
        "digest": digest,
        "commit": commit,
        "pull_request": 1,
        "run": "1-1",
        "at": when,
    }
    _put(shadow, deploy_record_key(digest), json.dumps(body).encode())


def write_shadow_pin(shadow: FolderStore, digest: str = DIGEST) -> None:
    """Shadow's pin, as the deploy job writes it after the digest's deploy record."""
    body = (json.dumps({"digest": digest}) + "\n").encode()
    try:
        etag = shadow.head(release_pin_key()).etag
        shadow.replace_if_match(release_pin_key(), body, sha256_of(body), etag)
    except BlobMissing:
        _put(shadow, release_pin_key(), body)


def plant_sample(paper: FolderStore, name: str = "chan-1", ended: bool = False) -> None:
    """The record of a sample's opening on paper's account, and of its end where `ended`."""
    at, sha = datetime(2026, 11, 2, 13, tzinfo=UTC), "a" * 64
    opened = SampleOpened(SAMPLE_FORMAT, "paper1", name, sha, at, "arn:aws:sts::1:a/b")
    _put(paper, sample_opened_key("paper1", name), encode(opened))
    if ended:
        end = SampleEnded(SAMPLE_FORMAT, "paper1", name, sha, 40, 90, at)
        _put(paper, sample_ended_key("paper1", name), encode(end))


def _done(code: int = 0, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, out, "")


class World:
    """Shadow's and paper's buckets, gh and the job's own two seams."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.shadow = FolderStore(tmp / "shadow")
        self.paper = FolderStore(tmp / "paper")
        self.attested = 0
        self.files = [{"filename": "src/ithildinruntime/core/keys.py"}]
        self.jobs: list[dict] | None = [
            {"name": "tofu apply (paper)", "status": "completed", "conclusion": "success"}
        ]
        self.reports: list[Reason | None] = []
        # What paper's pin named as each start of paper's VM was asked for.
        self.starts: list[str | None] = []
        self.start_fails = False
        self.pins: list[str] = []
        self.pin_fails = False
        self.before_pin = lambda: None
        self.before_read = None
        self.apply_error: Exception | None = None
        # infra.yml's runs on main, newest first, and each run's jobs, as GitHub lists them.
        # By default one push run of the digest's commit, whose paper VM job passed.
        self.commit = COMMIT
        self.vm_runs: list[dict] = [_infra_run(1, COMMIT)]
        self.vm_jobs: dict[int, list[dict]] = {1: [GATE_PASSED, _vm("completed", "success")]}
        self.api_reads: list[str] = []
        # A run's `total_count` where GitHub's count differs from the jobs it lists.
        self.job_counts: dict[int, int] = {}
        self.git = _same_commit
        self.head = "HEAD"
        self.now = lambda: NOW
        # Whether paper has a registered sample open, which the release owes a replay.
        self.sample = True
        self.samples_asked = 0
        # Whether the run reads paper's own records rather than `sample`.
        self.samples_read = False
        write_session(self.shadow)
        write_deploy(self.shadow)
        write_shadow_pin(self.shadow)

    def samples(self) -> tuple[OpenSample, ...]:
        self.samples_asked += 1
        return (OPEN,) if self.sample else ()

    def run(self, command: list[str]) -> subprocess.CompletedProcess:
        if command[:3] == ["gh", "attestation", "verify"]:
            assert command == [
                "gh", "attestation", "verify", f"oci://ghcr.io/{REPO}@{DIGEST}",
                "--repo", REPO,
                "--signer-workflow", f"{REPO}/.github/workflows/sign.yml",
                "--source-ref", "refs/heads/main",
                "--source-digest", self.commit,
            ]  # fmt: skip
            return _done(self.attested)
        if command[:3] == ["gh", "api", "--paginate"]:
            return _done(out=json.dumps({"files": self.files}))
        if command[:2] == ["gh", "api"] and len(command) == 3:
            return _done(out=json.dumps(self.api(command[2])))
        raise AssertionError(command)

    def api(self, path: str) -> dict:
        """One page of infra.yml's runs on main, or one run's jobs of every attempt."""
        self.api_reads.append(path)
        runs = f"repos/{REPO}/actions/workflows/infra.yml/runs?branch=main&per_page=20&page="
        if path.startswith(runs):
            page = int(path.removeprefix(runs))
            return {"workflow_runs": self.vm_runs[(page - 1) * 20 : page * 20]}
        found = re.fullmatch(
            rf"repos/{REPO}/actions/runs/(\d+)/jobs\?filter=all&per_page=100&page=(\d+)", path
        )
        assert found, path
        jobs, page = self.vm_jobs.get(int(found[1]), []), int(found[2])
        total = self.job_counts.get(int(found[1]), len(jobs))
        return {"total_count": total, "jobs": jobs[(page - 1) * 100 : page * 100]}

    def put_pin(self, body: bytes) -> None:
        self.before_pin()
        if self.pin_fails:
            raise OSError("the write did not succeed")
        try:
            etag = self.paper.head(release_pin_key()).etag
            self.paper.replace_if_match(release_pin_key(), body, sha256_of(body), etag)
        except BlobMissing:
            _put(self.paper, release_pin_key(), body)
        self.pins.append(json.loads(body)["digest"])

    def start_vm(self) -> None:
        self.starts.append(self.pins[-1] if self.pins else None)
        if self.start_fails:
            raise OSError("an account 123456789012 said no")

    def read_apply(self, repo: str, commit: str) -> list[dict] | None:
        if self.apply_error is not None:
            raise self.apply_error
        return self.jobs

    def job(self) -> ModuleType:
        return SCRIPT.Promote(
            REPO, "9-1", self.shadow, self.paper, self.put_pin, self.reports.append,
            run=self.run, read_apply=self.read_apply, now=lambda: self.now(),
            git=lambda args: self.git(args), head=self.head,
            samples=None if self.samples_read else self.samples, start_vm=self.start_vm,
        )  # fmt: skip

    def promote(self) -> int:
        return self.job()()


GATE_PASSED = {"name": "paper VM inputs", "status": "completed", "conclusion": "success"}


def _vm(
    status: str, conclusion: str | None = None, attempt: int = 1, apply: str | None = None
) -> dict:
    """One attempt of the paper VM job, whose `Apply` step concluded `apply` where given."""
    if apply is None:
        apply = {"success": "success", "skipped": "skipped"}.get(conclusion or "", "")
    steps = []
    if status == "completed" and conclusion != "skipped":
        steps = [
            {"name": "Refuse a commit that is not main's head", "status": "completed",
             "conclusion": "failure" if apply == "skipped" else "success"},
            {"name": "Apply", "status": "completed", "conclusion": apply or "failure"},
        ]  # fmt: skip
    return {
        "name": "tofu apply (paper VM)", "status": status, "conclusion": conclusion,
        "run_attempt": attempt, "steps": steps,
    }  # fmt: skip


def _infra_run(
    ran: int, commit: str, event: str = "push", status: str = "completed", branch: str = "main"
) -> dict:
    return {
        "id": ran, "head_sha": commit, "event": event, "head_branch": branch,
        "path": ".github/workflows/infra.yml", "status": status,
    }  # fmt: skip


def _same_commit(args: list[str]) -> subprocess.CompletedProcess:
    """git where paper's VM was built from the digest's own commit, on main's history."""
    if args[:2] == ["merge-base", "--is-ancestor"]:
        assert args[2:] == [COMMIT, "HEAD"], args
        return _done()
    assert args[:2] == ["diff", "--name-only"] and args[2] == args[3], args
    return _done()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _pin(world: World) -> str | None:
    try:
        return json.loads(world.paper.get(release_pin_key()))["digest"]
    except BlobMissing:
        return None


def test_a_digest_is_promoted_once(world: World, capsys) -> None:
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    # The record names the digest and what it owes, and the pin names the digest after it.
    assert record == {
        "format": 1, "digest": DIGEST, "commit": COMMIT, "run": "9-1",
        "at": "2026-12-04T02:00:00Z",
        "replay_owed": [{"registration": "chan-1", "why": "it has opened and has not ended"}],
    }  # fmt: skip
    assert _pin(world) == DIGEST and world.reports == [None]
    out = capsys.readouterr().out
    assert "10 of 10 steps passed" in out
    # A second run changes nothing.
    assert world.promote() == 0
    assert world.pins == [DIGEST] and world.reports == [None, None]
    assert "Paper's pin already names the digest" in capsys.readouterr().out


@pytest.mark.parametrize("sample", [True, False], ids=["sample-open", "no-sample"])
def test_a_release_starts_paper_s_vm_once_its_pin_is_written(world: World, sample: bool) -> None:
    world.sample = sample
    assert world.promote() == 0
    assert world.starts == [DIGEST]
    # Paper already has the digest, so a second run starts nothing.
    assert world.promote() == 0 and world.starts == [DIGEST]


def test_a_run_that_writes_no_pin_starts_no_vm(world: World) -> None:
    world.pin_fails = True
    assert world.promote() == 1 and world.starts == []


def test_a_start_aws_refuses_prints_the_same_with_a_sample_open_or_not(
    tmp_path: Path, capsys
) -> None:
    printed = []
    for name in ("open", "none"):
        world = World(tmp_path / name)
        world.sample, world.start_fails = name == "open", True
        printed.append(_output(world, capsys, 1))
    assert printed[0] == printed[1] and "AWS did not start paper's VM" in printed[0]


def test_a_start_aws_refuses_fails_the_run_and_keeps_the_release(world: World, capsys) -> None:
    world.start_fails = True
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert "::error::AWS did not start paper's VM, and paper has the release." in out
    assert "123456789012" not in out
    # The release stands, so no refusal is reported.
    assert _pin(world) == DIGEST and world.reports == [None]


def test_the_start_names_paper_s_own_group_and_one_vm(world: World, monkeypatch) -> None:
    asked: list[tuple[str, int, dict]] = []

    real, built = SCRIPT._client, []

    def client(service: str, tries: int = 1):
        made = real(service, tries)
        if service == "autoscaling":
            assert made.meta.config.retries["total_max_attempts"] == tries
            # botocore's own check of the call, with no call made.
            monkeypatch.setattr(
                made, "_make_api_call", lambda call, fields: asked.append((call, tries, fields))
            )
        return made

    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT)):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(SCRIPT, "runs_main_head", lambda repo, commit: True)
    monkeypatch.setattr(SCRIPT, "_client", client)
    monkeypatch.setattr(SCRIPT, "Promote", lambda *args, **seams: built.append(seams) or int)
    assert SCRIPT.main([REPO], now=lambda: datetime(2026, 12, 6, 19, 40, tzinfo=UTC)) == 0
    built[0]["start_vm"]()
    machine = tomllib.loads((ROOT / "host" / "paper" / "machine.toml").read_text())
    size = {"AutoScalingGroupName": machine["group"], "DesiredCapacity": 1}
    assert asked == [("SetDesiredCapacity", 5, size)]


def test_a_re_run_after_a_failed_pin_write_goes_on_from_its_record(world: World, capsys) -> None:
    world.pin_fails = True
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None
    assert "The pin may name either digest" in capsys.readouterr().out
    world.pin_fails = False
    assert world.promote() == 0
    assert _pin(world) == DIGEST
    assert "a run before created names this digest" in capsys.readouterr().out


def _set_switch(world: World) -> None:
    _put(world.paper, kill_switch_key("paper1"), b'{"pulled": true}')


def _block_shadow(world: World) -> None:
    _put(world.shadow, blocked_record_key(DIGEST), b"{}")


def _block_paper(world: World) -> None:
    _put(world.paper, blocked_record_key(DIGEST), b"{}")


def _pause(world: World) -> None:
    _put(world.paper, promotion_pause_key(), b'{"format": 1}')


def _override(world: World) -> None:
    _put(world.paper, override_key("paper1", "b" * 64), b"{}")


def _lost_lease(world: World) -> None:
    lease = Lease(
        format=1, vm="vm", boot="boot", container="c", restart_count=0, handler="h",
        release=OLDER, run="2026-12-03", taken=AT, expires=AT + timedelta(minutes=5),
        status=None, count=1, owed=False, owed_from=None, owed_expired=None,
    )  # fmt: skip
    _put(world.paper, account_lease_key("paper1"), encode(lease))


def _halt(world: World) -> None:
    _put(world.paper, "accounts/paper1/halts/execution-recover-20261203T204000Z-01.json", b"{}")


def _loss_stop(world: World) -> None:
    _put(world.paper, loss_stop_key("paper1"), b"{}")


def _no_deploy(world: World) -> None:
    world.shadow = FolderStore(world.tmp / "bare")
    write_session(world.shadow)


def _no_deploy_beside_shadow_s_pin(world: World) -> None:
    _no_deploy(world)
    write_shadow_pin(world.shadow)


def _unattested(world: World) -> None:
    world.attested = 1


def _no_single_apply_run(world: World) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.apply_error = ValueError("two push runs")


class _Hiding(FolderStore):
    """Shadow's store, answering that one key it holds is missing, as a hand delete would."""

    def __init__(self, root: Path, hidden: str) -> None:
        super().__init__(root)
        self.hidden = hidden

    def head(self, key: str):
        if key == self.hidden:
            raise BlobMissing(key, "missing")
        return super().head(key)

    def get(self, key: str) -> bytes:
        if key == self.hidden:
            raise BlobMissing(key, "missing")
        return super().get(key)


def _hide(world: World, key: str) -> None:
    world.shadow = _Hiding(world.tmp / "hiding", key)
    write_session(world.shadow)
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)


def _no_plan(world: World) -> None:
    _hide(world, plan_key("shadow", RUN))


def _stop_gone(world: World) -> None:
    _hide(world, run_stop_key("shadow", RUN))


def _gh_api_answers(world: World, answer: subprocess.CompletedProcess) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    run = world.run

    def answered(command: list[str]) -> subprocess.CompletedProcess:
        return answer if command[:3] == ["gh", "api", "--paginate"] else run(command)

    world.run = answered


def _commit_unread(world: World) -> None:
    _gh_api_answers(world, _done(1))


def _commit_not_json(world: World) -> None:
    _gh_api_answers(world, _done(out="not json"))


def _apply_unreadable(world: World) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.apply_error = SCRIPT.wait_for_checks.Unreadable("gh: 502")


def _apply_failed(world: World) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.jobs = [{"name": "tofu apply (paper)", "status": "completed", "conclusion": "failure"}]


def _outside_fill(world: World) -> None:
    # Paper's book holds a fill whose confirmation the owner's blob does not give.
    from ithildinruntime.journal import Journal
    from tests.support.journals import bring_in, fill, opening, read

    journal = Journal(world.paper, "paper1", "f" * 32)
    _, view = journal.record(journal.view(), opening(account="paper1"), AT)
    journal.record(view, read(AT), AT)
    bring_in(journal, fill("x::1", "x-1", 1), account="paper1", stored=False, at=AT)


def _fill_in_dispute(world: World) -> None:
    # Paper's broker reported one fill twice with two contents, and no person has ended it.
    from ithildinruntime.journal import Journal
    from tests.support.journals import add, decision, disputed, fill, opening, planned, read, route

    journal = Journal(world.paper, "paper1", "f" * 32)
    order = planned(1, 4)
    for made in (
        opening(account="paper1"),
        read(),
        decision(order),
        *route("PartlyFilled", order),
        disputed(fill("b1-f1", "b1", 3)),
    ):
        add(journal, made)


REFUSALS = [
    (_block_shadow, Reason.BLOCKED, "ithildin-runtime-shadow's bucket"),
    (_block_paper, Reason.BLOCKED, "ithildin-runtime-paper's bucket"),
    (_pause, Reason.PAUSED, "a person paused promotion to paper"),
    (_no_deploy_beside_shadow_s_pin, Reason.CHECK_FAILED, "no deploy record"),
    (_no_deploy, Reason.CHECK_FAILED, "shadow holds no pin"),
    (_unattested, Reason.CHECK_FAILED, "no attestation by"),
    (_apply_failed, Reason.CHECK_FAILED, "tofu apply (paper) job did not pass"),
    (_no_single_apply_run, Reason.CHECK_FAILED, "GitHub named no single infra.yml run"),
    (_apply_unreadable, Reason.READ_FAILED, "gh could not read infra.yml's runs"),
    (_commit_unread, Reason.READ_FAILED, "did not answer a read of the commit"),
    (_commit_not_json, Reason.READ_FAILED, "answered with what is not JSON"),
    (_no_plan, Reason.READ_FAILED, "has a stop record and no plan"),
    (_stop_gone, Reason.READ_FAILED, "stop record was listed and is gone"),
]


@pytest.mark.parametrize("sample", [True, False], ids=["sample-open", "no-sample"])
@pytest.mark.parametrize(("breaks", "reason", "said"), REFUSALS)
def test_each_refusal_writes_nothing_and_reports_its_reason(
    world: World, capsys, breaks, reason: Reason, said: str, sample: bool
) -> None:
    world.sample = sample
    _refuses(world, capsys, breaks, reason, said)


def _refuses(world: World, capsys, breaks, reason: Reason, said: str) -> None:
    breaks(world)
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert said in out and f"refused, for {reason}" in out
    assert world.reports == [reason]
    assert world.pins == [] and _pin(world) is None
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))


@pytest.mark.parametrize(
    ("lands", "reason"), [(_block_paper, Reason.BLOCKED), (_pause, Reason.PAUSED)]
)
def test_a_block_or_a_pause_that_lands_while_the_run_reads_refuses(
    world: World, monkeypatch, capsys, lands, reason: Reason
) -> None:
    # Step 8 is the job's last read, so one that lands during the reads before it is seen.
    job = world.job()
    host_files = job.host_files

    def read_then_land() -> None:
        host_files()
        lands(world)

    monkeypatch.setattr(job, "host_files", read_then_land)
    assert job() == 1
    assert world.reports == [reason] and _pin(world) is None
    assert f"step 8 of 10 refused, for {reason}" in capsys.readouterr().out


def test_the_block_and_pause_reads_are_the_last_step_before_the_writes(world: World) -> None:
    job = world.job()
    assert [step for _, step in job.steps()][-3:] == [job.not_blocked, job.record, job.pin]


def test_a_block_is_the_reason_given_where_a_pause_stands_too(world: World) -> None:
    # The drill of a blocked release reads its page while the rollback's pause still stands.
    _block_paper(world)
    _pause(world)
    assert world.promote() == 1
    assert world.reports == [Reason.BLOCKED] and _pin(world) is None


def test_a_pause_refuses_every_digest_until_it_is_lifted(world: World, capsys) -> None:
    """Unlike a block, a pause names no digest, so a new merge's digest is refused too."""
    _pause(world)
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert "step 8 of 10 refused, for promotion-paused" in out
    assert "neither shadow's bucket nor paper's blocks the digest, and no pause" in out
    world.paper.delete_if_match(promotion_pause_key(), world.paper.head(promotion_pause_key()).etag)
    assert world.promote() == 0
    assert _pin(world) == DIGEST


def test_a_key_that_only_starts_with_the_pause_s_name_is_no_pause(world: World) -> None:
    _put(world.paper, promotion_pause_key() + ".old", b"{}")
    assert world.promote() == 0
    assert _pin(world) == DIGEST


def test_a_pause_listing_that_fails_refuses_rather_than_reading_as_no_pause(world: World) -> None:
    class Failing(FolderStore):
        def list(self, prefix: str, after: str | None):
            if prefix == promotion_pause_key():
                raise StoreUnavailable(prefix, "503 SlowDown")
            return super().list(prefix, after)

    world.paper = Failing(world.tmp / "paper")
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def test_the_pause_is_read_by_a_listing_the_role_already_holds() -> None:
    """The promotion role holds no read of the pause's key, and lists paper's whole bucket."""
    policy = json.loads(
        (ROOT / "infra/modules/bootstrap/tests/policies/paper/promotion.json").read_text()
    )
    gets = [
        r
        for s in policy["Statement"]
        if s["Effect"] == "Allow" and "s3:GetObject" in s["Action"]
        for r in s["Resource"]
    ]
    assert not any("promotion-pause" in r for r in gets)
    lists = [
        s for s in policy["Statement"] if s["Effect"] == "Allow" and "s3:ListBucket" in s["Action"]
    ]
    assert any(
        r == "arn:aws:s3:::ithildin-runtime-paper" and "Condition" not in s
        for s in lists
        for r in ([s["Resource"]] if isinstance(s["Resource"], str) else s["Resource"])
    ), lists


def test_a_read_that_fails_refuses_rather_than_reading_as_no_block(world: World) -> None:
    class Failing(FolderStore):
        def head(self, key: str):
            if key.startswith("release/blocked/"):
                raise StoreUnavailable(key, "503 SlowDown")
            return super().head(key)

    world.paper = Failing(world.tmp / "paper")
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def _only_session(world: World, **session) -> None:
    """Shadow holding one session, written with these changes, and its deploy record."""
    world.shadow = FolderStore(world.tmp / "only")
    write_session(world.shadow, **session)
    write_deploy(world.shadow)


def test_an_apply_still_running_waits(world: World) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.jobs = [{"name": "tofu apply (paper)", "status": "in_progress", "conclusion": None}]
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None


def test_a_fault_of_the_job_s_own_pages_as_a_check_that_failed(
    world: World, monkeypatch, capsys
) -> None:
    job = world.job()
    monkeypatch.setattr(job, "attested", lambda: 1 / 0)
    assert job() == 1
    assert world.reports == [Reason.CHECK_FAILED]
    out = capsys.readouterr().out
    assert "raised ZeroDivisionError" in out and "division" not in out

    def leaky() -> None:
        raise RuntimeError("arn:aws:s3:::bucket-123456789012")

    monkeypatch.setattr(job, "attested", leaky)
    assert job() == 1
    out = capsys.readouterr().out
    assert "raised RuntimeError" in out and "123456789012" not in out


def test_the_job_names_the_role_s_keys() -> None:
    # The bootstrap's policy grants these, and infra/modules/bootstrap's tests pin it.
    assert promotion_record_key(DIGEST) == f"release/promotions/{DIGEST}.json"
    assert SCRIPT.SHADOW.bucket == "ithildin-runtime-shadow"
    assert SCRIPT.PAPER.bucket == "ithildin-runtime-paper"


def _promote_job() -> dict:
    loaded = yaml.safe_load((ROOT / ".github" / "workflows" / "promote.yml").read_text())
    return loaded


def test_the_workflow_passes_the_run_s_own_commit() -> None:
    (job,) = _promote_job()["jobs"].values()
    (step,) = [s for s in job["steps"] if "promote_paper.py" in s.get("run", "")]
    assert step["env"]["COMMIT"] == "${{ github.sha }}"
    assert step["env"]["EVENT"] == "${{ github.event_name }}"


def test_the_workflow_masks_the_account_id() -> None:
    (job,) = _promote_job()["jobs"].values()
    (login,) = [s for s in job["steps"] if "configure-aws-credentials" in s.get("uses", "")]
    assert login["with"]["mask-aws-account-id"] is True


def test_the_workflow_reads_no_secret_but_the_role_s_arn() -> None:
    text = (ROOT / ".github" / "workflows" / "promote.yml").read_text()
    assert set(re.findall(r"secrets\.(\w+)", text)) == {"AWS_PAPER_PROMOTION_ROLE_ARN"}


def test_the_workflow_runs_the_script_on_its_schedule_and_an_input_free_dispatch() -> None:
    loaded = _promote_job()
    # PyYAML reads the key `on` as True.
    assert set(loaded[True]) == {"schedule", "workflow_dispatch"}
    assert loaded[True]["workflow_dispatch"] is None
    (job,) = loaded["jobs"].values()
    assert job["environment"] == "paper-promotion"
    assert job["concurrency"] == {"group": "promote-paper", "cancel-in-progress": False}
    run = "\n".join(step.get("run", "") for step in job["steps"])
    assert "scripts/promote_paper.py" in run and "--locked" in run


class Recording:
    """A store that records each call a promotion makes, as the S3 action it needs."""

    def __init__(self, store: FolderStore, calls: list[tuple[str, str]]) -> None:
        self.store, self.calls = store, calls

    def get(self, key: str) -> bytes:
        self.calls.append(("s3:GetObject", key))
        return self.store.get(key)

    def head(self, key: str):
        self.calls.append(("s3:GetObject", key))
        return self.store.head(key)

    def list(self, prefix: str, after: str | None) -> list[str]:
        self.calls.append(("s3:ListBucket", prefix))
        return self.store.list(prefix, after)

    def create(self, key: str, data: bytes, sha256: str) -> str:
        self.calls.append(("s3:PutObject", key))
        return self.store.create(key, data, sha256)

    def __getattr__(self, name: str):
        raise AssertionError(f"a promotion calls the store's {name}, which no test grants")


def _account_hold(world: World) -> None:
    key = account_halt_key("paper1", "execution", BOOK_DIFFERS, AT, 1)
    _put(world.paper, key, b"{}")


def _strategy_off(world: World) -> None:
    _put(world.paper, off_switch_key("paper1", "chan_bollinger"), b"{}")


def _unreadable_lease(world: World) -> None:
    _put(world.paper, account_lease_key("paper1"), b"not a lease")


def _strategy_halt(world: World) -> None:
    key = "accounts/paper1/strategies/chan_bollinger/halts/alpha-20261203T204000Z-01.json"
    _put(world.paper, key, b"{}")


@pytest.mark.parametrize("sample", [True, False], ids=["sample-open", "no-sample"])
@pytest.mark.parametrize(
    "setup",
    [None, _halt, _pause, _block_paper],
)
def test_every_call_a_promotion_makes_is_one_the_role_and_shadows_bucket_grant(
    world: World, setup, sample: bool
) -> None:
    from tests.test_shadow_bootstrap import PAPER_POLICIES, _list, allowed

    # The run reads the records through the real seam: an opening alone, or one with its end.
    world.samples_read = True
    plant_sample(world.paper, ended=not sample)
    calls = {"shadow": [], "paper": []}
    if setup is not None:
        setup(world)
    world.shadow = Recording(world.shadow, calls["shadow"])
    world.paper = Recording(world.paper, calls["paper"])
    world.promote()
    assert calls["shadow"] and calls["paper"]
    if setup is None:
        assert ("s3:PutObject", promotion_record_key(DIGEST)) in calls["paper"]
        assert ("s3:GetObject", sample_opened_key("paper1", "chan-1")) in calls["paper"]
        ended = ("s3:GetObject", sample_ended_key("paper1", "chan-1"))
        assert (ended in calls["paper"]) is not sample
    assert ("s3:GetObject", release_pin_key()) in calls["shadow"]
    shadow_reads = _list(ROOT / "infra" / "shadow" / "bucket" / "main.tf", "promotion_reads")
    for where, made in calls.items():
        bucket = f"arn:aws:s3:::ithildin-runtime-{where}"
        for action, key in made:
            resource = bucket if action == "s3:ListBucket" else f"{bucket}/{key}"
            assert allowed("promotion", action, resource, folder=PAPER_POLICIES), (where, key)
            if where == "shadow" and action == "s3:GetObject":
                patterns = [f"{bucket}/{k}" for k in shadow_reads]
                assert _matches(patterns, resource), key


# What stops paper or once held a release back from it, and what a stop's record can hold.
STANDING = [
    _halt, _strategy_halt, _account_hold, _outside_fill, _fill_in_dispute, _set_switch,
    _loss_stop, _strategy_off, _override, _lost_lease, _unreadable_lease,
]  # fmt: skip
# Where paper's halts, switches, stops, overrides, journal and lease sit.
STOPS_AT = ("accounts/", "journal/", "leases/")


@pytest.mark.parametrize("sample", [True, False], ids=["sample-open", "no-sample"])
@pytest.mark.parametrize("plant", STANDING)
def test_paper_takes_a_release_whatever_stops_it_and_the_stop_stands(
    world: World, plant, sample: bool
) -> None:
    world.sample = sample
    plant(world)
    before = {key: world.paper.get(key) for key in world.paper.list("", None)}
    assert any(key.startswith(STOPS_AT) for key in before)
    calls: list[tuple[str, str]] = []
    store, world.paper = world.paper, Recording(world.paper, calls)
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == DIGEST
    assert [c for c in calls if c[1].startswith(STOPS_AT)] == []
    after = {key: store.get(key) for key in store.list("", None)}
    wrote = {key for key, data in after.items() if before.get(key) != data}
    assert wrote == {promotion_record_key(DIGEST), release_pin_key()} and set(before) <= set(after)


def _matches(patterns: list[str], value: str) -> bool:
    return any(
        re.fullmatch("".join(".*" if c == "*" else re.escape(c) for c in p), value)
        for p in patterns
    )


def test_the_job_reports_to_the_namespace_and_reasons_the_check_alarms_on() -> None:
    policy = json.loads(
        (ROOT / "infra/modules/bootstrap/tests/policies/paper/promotion.json").read_text()
    )
    (report,) = [s for s in policy["Statement"] if s["Sid"] == "ReportToThePromotionCheck"]
    assert report["Action"] == ["cloudwatch:PutMetricData"] and report["Effect"] == "Allow"
    assert report["Condition"]["StringEquals"]["cloudwatch:namespace"] == SCRIPT.NAMESPACE
    text = (ROOT / "infra/modules/bootstrap/promotion.tf").read_text()
    assert f'promotion_namespace = "{SCRIPT.NAMESPACE}"' in text
    block = text.split("promotion_reasons = {", 1)[1].split("\n  }", 1)[0]
    assert re.findall(r'^\s*"([a-z-]+)"\s*=', block, re.MULTILINE) == [r.value for r in Reason]


def test_a_fault_of_the_job_s_own_writes_nothing_after_it(world: World, monkeypatch) -> None:
    job = world.job()
    monkeypatch.setattr(job, "compared", lambda: 1 / 0)
    assert job() == 1
    assert world.pins == [] and _pin(world) is None
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))


def _promote_older_first(world: World) -> None:
    """Paper took OLDER, then DIGEST, each with its record, as two nights' runs leave them."""
    for digest, at in ((OLDER, "2026-12-01T23:00:00Z"), (DIGEST, "2026-12-03T23:00:00Z")):
        body = {"format": 1, "digest": digest, "at": at}
        _put(world.paper, promotion_record_key(digest), json.dumps(body).encode())
    world.put_pin((json.dumps({"digest": DIGEST}) + "\n").encode())
    world.pins.clear()


def test_a_shadow_rolled_back_onto_a_digest_paper_moved_past_never_takes_paper_back(
    world: World, capsys
) -> None:
    _promote_older_first(world)
    # Shadow went back to OLDER and ran a session on it.
    world.shadow = FolderStore(world.tmp / "rolled-back")
    _put(world.shadow, blocked_record_key(DIGEST), b"{}")
    write_session(world.shadow, release=OLDER)
    write_deploy(world.shadow, OLDER)
    write_deploy(world.shadow, DIGEST)
    write_shadow_pin(world.shadow, OLDER)
    assert world.promote() == 0
    assert world.pins == [] and _pin(world) == DIGEST and world.reports == [None]
    out = capsys.readouterr().out
    assert "shadow deployed after this one" in out and "steps passed" not in out


def test_a_shadow_rolled_back_onto_a_digest_paper_never_took_never_moves_paper_back(
    world: World, capsys
) -> None:
    # Paper took DIGEST alone. Shadow went back to OLDER, deployed before it, which paper
    # never held, and ran a session on it.
    assert world.promote() == 0 and _pin(world) == DIGEST
    world.pins.clear()
    world.shadow = FolderStore(world.tmp / "rolled-back-unpromoted")
    write_session(world.shadow, release=OLDER)
    write_deploy(world.shadow, OLDER)
    write_deploy(world.shadow, DIGEST)
    write_shadow_pin(world.shadow, OLDER)
    capsys.readouterr()
    assert world.promote() == 0
    assert world.pins == [] and _pin(world) == DIGEST
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(OLDER))
    assert "shadow deployed after this one" in capsys.readouterr().out


def test_a_re_run_after_a_failed_pin_write_over_an_earlier_digest_writes_the_pin(
    world: World,
) -> None:
    _put(
        world.paper,
        promotion_record_key(OLDER),
        json.dumps({"format": 1, "digest": OLDER, "at": "2026-12-01T23:00:00Z"}).encode(),
    )
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    write_deploy(world.shadow, OLDER)
    world.pins.clear()
    world.pin_fails = True
    assert world.promote() == 1
    world.pin_fails = False
    assert world.promote() == 0 and _pin(world) == DIGEST


@pytest.mark.parametrize(
    ("pin", "said"),
    [
        ({"digest": OLDER}, "shadow holds no deploy record of paper's pinned digest"),
        ({"digest": None}, "paper's pin names no digest"),
        ({"digest": "not a digest"}, "paper's pin names no digest"),
        ({}, "paper's pin names no digest"),
    ],
    ids=["never-deployed-on-shadow", "null", "not-a-digest", "no-digest"],
)
def test_a_pin_the_job_cannot_place_in_shadow_s_deploys_refuses(
    world: World, capsys, pin, said: str
) -> None:
    # Shadow holds no deploy record of OLDER here, so neither digest's time can be compared.
    _put(world.paper, release_pin_key(), (json.dumps(pin) + "\n").encode())
    written = world.paper.get(release_pin_key())
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and world.pins == []
    assert world.paper.get(release_pin_key()) == written
    out = capsys.readouterr().out
    assert said in out and "the step raised" not in out


@pytest.mark.parametrize(
    ("deploy", "names"),
    [
        ({"at": "2026-12-01T20:00:00"}, "names no time"),
        ({"at": None}, "names no time"),
        ({"at": "yesterday"}, "names no time"),
        ({"digest": "sha256:" + "c" * 64}, "names another digest"),
        # A record naming no digest, or not JSON at all, reads as naming another, as step 4's does.
        ({"digest": None}, "names another digest"),
        (None, "names another digest"),
    ],
    ids=["no-zone", "not-a-string", "malformed", "another-digest", "no-digest", "not-json"],
)
@pytest.mark.parametrize(
    ("bad", "which"),
    [(OLDER, "paper's pinned digest"), (DIGEST, "the digest")],
    ids=["pinned", "judged"],
)
def test_a_deploy_record_the_rule_cannot_read_refuses(
    world: World, capsys, deploy, names, bad, which
) -> None:
    world.shadow = FolderStore(world.tmp / "bad-deploy")
    write_session(world.shadow)
    for digest in (OLDER, DIGEST):
        if digest != bad:
            write_deploy(world.shadow, digest)
    body = {"format": 1, "digest": bad, "commit": COMMIT, "at": "2026-12-01T20:00:00Z"}
    data = b"not json" if deploy is None else json.dumps({**body, **deploy}).encode()
    _put(world.shadow, deploy_record_key(bad), data)
    write_shadow_pin(world.shadow)
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    world.pins.clear()
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) == OLDER
    out = capsys.readouterr().out
    assert f"deploy record of {which} {names}" in out and "step 2 of 10" in out


@pytest.mark.parametrize(
    ("deploy", "step", "said"),
    [
        ({"digest": "sha256:" + "c" * 64}, 3, "names another digest"),
        ({"commit": None}, 4, "names another digest or no commit"),
    ],
    ids=["another-digest", "no-commit"],
)
def test_a_deploy_record_no_step_can_read_refuses(
    world: World, capsys, deploy, step: int, said: str
) -> None:
    # With no pin, step 2 reads no deploy record. Step 3 reads its digest and time, and step 4
    # its commit.
    world.shadow = FolderStore(world.tmp / "step-4")
    write_session(world.shadow)
    body = {"format": 1, "digest": DIGEST, "commit": COMMIT, "at": "2026-12-03T14:00:00Z"}
    _put(world.shadow, deploy_record_key(DIGEST), json.dumps({**body, **deploy}).encode())
    write_shadow_pin(world.shadow)
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None
    out = capsys.readouterr().out
    assert said in out and f"step {step} of 10" in out


class _Unanswering(FolderStore):
    def create(self, key: str, data: bytes, sha256: str) -> None:
        raise StoreUnavailable(key, "no answer")


def test_a_promotion_record_that_cannot_be_created_refuses(tmp_path: Path) -> None:
    with pytest.raises(Refused) as refused:
        promotion.promotion_record(_Unanswering(tmp_path), DIGEST, COMMIT, "9-1", NOW)
    assert refused.value.reason is Reason.CHECK_FAILED
    assert "the promotion record could not be created: no answer" in refused.value.why


class _Vanishing(FolderStore):
    # Answers that the record exists, then that it is missing, as a delete by hand between the
    # two calls would.
    def create(self, key: str, data: bytes, sha256: str) -> None:
        raise KeyExists(key, "exists")

    def get(self, key: str) -> bytes:
        raise BlobMissing(key, "missing")


def test_a_kept_promotion_record_that_cannot_be_read_back_refuses(tmp_path: Path) -> None:
    with pytest.raises(Refused) as refused:
        promotion.promotion_record(_Vanishing(tmp_path), DIGEST, COMMIT, "9-1", NOW)
    assert refused.value.reason is Reason.CHECK_FAILED
    assert "a run before created is gone" in refused.value.why


@pytest.mark.parametrize("kept", [{"digest": OLDER}, None], ids=["another-digest", "not-json"])
def test_a_kept_promotion_record_naming_another_or_no_digest_refuses(tmp_path: Path, kept) -> None:
    # A record written between step 2 and step 9, which only a hand write can be.
    paper = FolderStore(tmp_path)
    data = b"not json" if kept is None else json.dumps(kept).encode()
    _put(paper, promotion_record_key(DIGEST), data)
    with pytest.raises(Refused) as refused:
        promotion.promotion_record(paper, DIGEST, COMMIT, "9-1", NOW)
    assert refused.value.reason is Reason.CHECK_FAILED
    assert "kept for the digest names another digest" in refused.value.why


def test_a_judged_digest_with_no_deploy_record_refuses_at_step_2(world: World, capsys) -> None:
    world.shadow = FolderStore(world.tmp / "no-deploy")
    write_session(world.shadow)
    write_deploy(world.shadow, OLDER)
    write_shadow_pin(world.shadow)
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    world.pins.clear()
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) == OLDER
    out = capsys.readouterr().out
    assert "shadow holds no deploy record of the digest" in out and "step 2 of 10" in out


def test_a_pin_on_the_digest_with_no_record_still_writes_the_record(world: World) -> None:
    world.put_pin((json.dumps({"digest": DIGEST}) + "\n").encode())
    world.pins.clear()
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["digest"] == DIGEST and _pin(world) == DIGEST


def test_a_pin_on_a_digest_deployed_at_the_same_instant_is_kept(world: World, capsys) -> None:
    # Two digests one deploy time apart cannot come from the deploy job, so the pin stays.
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    write_deploy(world.shadow, OLDER, at="2026-12-03T14:00:00Z")
    world.pins.clear()
    assert world.promote() == 0
    assert world.pins == [] and _pin(world) == OLDER
    said = (
        "Paper's pin names a digest shadow deployed after this one or at the same instant, "
        "so paper keeps it"
    )
    assert said in capsys.readouterr().out


def test_a_deploy_record_with_no_time_refuses(world: World, capsys) -> None:
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    write_deploy(world.shadow, OLDER, at="yesterday")
    world.pins.clear()
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) == OLDER
    assert "deploy record of paper's pinned digest names no time" in capsys.readouterr().out


def test_a_kept_record_naming_another_digest_refuses(world: World, capsys) -> None:
    body = {"format": 1, "digest": OLDER, "at": "2026-12-03T23:00:00Z"}
    _put(world.paper, promotion_record_key(DIGEST), json.dumps(body).encode())
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None
    # Step 2 refuses it, before the job judges shadow or reads anything else.
    assert "step 2 of 10 refused" in capsys.readouterr().out


def test_what_a_run_reports_is_what_the_check_s_alarms_read() -> None:
    text = (ROOT / "infra/modules/bootstrap/promotion.tf").read_text()
    assert 'metric_name = "Ran"' in text and 'metric_name         = "Refused"' in text
    assert "dimensions          = { Reason = each.key }" in text
    assert SCRIPT.metric_data(None) == [{"MetricName": "Ran", "Value": 1, "Unit": "Count"}]
    for reason in Reason:
        ran, refused = SCRIPT.metric_data(reason)
        assert ran["MetricName"] == "Ran"
        assert refused["MetricName"] == "Refused" and refused["Value"] == 1
        assert refused["Dimensions"] == [{"Name": "Reason", "Value": reason.value}]


def test_a_report_that_fails_exits_failed_and_prints_none_of_its_error(
    world: World, capsys
) -> None:
    def report(reason: Reason | None) -> None:
        raise RuntimeError("arn:aws:cloudwatch:us-east-1:123456789012 refused")

    job = world.job()
    job.report = report
    assert job() == 1
    out = capsys.readouterr().out
    assert "could not report to the promotion check" in out and "123456789012" not in out


@pytest.mark.parametrize(
    ("answer", "head"),
    [(_done(out="c" * 40 + "\n"), True), (_done(out="e" * 40 + "\n"), False), (_done(1), False)],
    ids=["head", "older", "no-answer"],
)
def test_only_a_run_of_main_s_head_promotes(answer, head: bool) -> None:
    seen: list[list[str]] = []

    def run(command: list[str]) -> subprocess.CompletedProcess:
        seen.append(command)
        return answer

    assert SCRIPT.runs_main_head(REPO, COMMIT, run) is head
    assert seen == [["gh", "api", f"repos/{REPO}/git/ref/heads/main", "--jq", ".object.sha"]]


def test_a_run_whose_commit_is_not_main_s_head_reaches_no_store(monkeypatch, capsys) -> None:
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT)):
        monkeypatch.setenv(name, value)
    asked: list[tuple[str, str]] = []

    def head(repo: str, commit: str) -> bool:
        asked.append((repo, commit))
        return False

    def no_client(name: str) -> None:
        raise AssertionError(f"a run off main's head made a {name} client")

    monkeypatch.setattr(SCRIPT, "runs_main_head", head)
    monkeypatch.setattr(SCRIPT, "_client", no_client)
    # A Sunday, so the session-hours check passes whenever the suite runs.
    sunday = datetime(2026, 12, 6, 19, 40, tzinfo=UTC)
    assert SCRIPT.main([REPO], now=lambda: sunday) == 1
    assert asked == [(REPO, COMMIT)]
    assert "not main's head" in capsys.readouterr().out
    monkeypatch.delenv("COMMIT")
    assert SCRIPT.main([REPO], now=lambda: sunday) == 1 and asked == [(REPO, COMMIT)]


@pytest.mark.parametrize(
    ("at", "inside"),
    [
        # Monday 2026-12-07, New York on standard time, UTC−5.
        (datetime(2026, 12, 7, 13, 59, 59, tzinfo=UTC), False),
        (datetime(2026, 12, 7, 14, 0, tzinfo=UTC), True),
        (datetime(2026, 12, 7, 22, 29, 59, tzinfo=UTC), True),
        (datetime(2026, 12, 7, 22, 30, tzinfo=UTC), False),
        # Friday 2026-07-03, a market holiday on daylight time, UTC−4: the timers still run.
        (datetime(2026, 7, 3, 13, 0, tzinfo=UTC), True),
        (datetime(2026, 7, 3, 21, 30, tzinfo=UTC), False),
        # Saturday and Sunday run no session.
        (datetime(2026, 12, 5, 15, 0, tzinfo=UTC), False),
        (datetime(2026, 12, 6, 19, 40, tzinfo=UTC), False),
        # 23:00 UTC on a Friday is 18:00 in New York, after the stop.
        (datetime(2026, 12, 4, 23, 0, tzinfo=UTC), False),
    ],
    ids=["before-timer", "at-timer", "before-stop", "at-stop", "holiday", "holiday-after",
         "saturday", "sunday", "first-slot"],
)  # fmt: skip
def test_no_run_promotes_inside_paper_s_session_hours(at: datetime, inside: bool) -> None:
    assert SCRIPT.in_session_hours(at) is inside


def test_every_scheduled_slot_falls_outside_paper_s_session_hours() -> None:
    # A whole year of slots, under both of New York's clocks, at their cron times. The slots are
    # written out by hand, so the assertion on the crons below changes with them.
    slots = [
        datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=d, hours=h, minutes=m)
        for d in range(365) for h in (23, *range(13)) for m in (0, 15, 30, 45)
    ]  # fmt: skip
    crons = [entry["cron"] for entry in _promote_job()[True]["schedule"]]
    assert crons == ["*/15 23 * * *", "*/15 0-12 * * *"]
    assert not [at for at in slots if SCRIPT.in_session_hours(at)]


def test_the_silence_alarm_s_bound_covers_the_longest_gap_the_crons_allow() -> None:
    # Two nights that each report can sit apart from the first slot of one to the last slot
    # of the next. The alarm fires once every hour of its bound reads no report, so the bound
    # is the first whole hour past that gap: shorter pages on a night that reported, and
    # longer pages later than the crons need.
    slots = sorted(
        timedelta(hours=hour, minutes=minute)
        for entry in _promote_job()[True]["schedule"]
        for minutes, hours in [_cron_slots(entry["cron"])]
        for hour in hours
        for minute in minutes
    )
    day = timedelta(days=1)
    # The day's longest wait between slots is the gap between nights, so a night starts on
    # the slot after it and ends on the slot before it, the next day where it crosses midnight.
    waits = [(slots[(i + 1) % len(slots)] - at) % day for i, at in enumerate(slots)]
    first = slots[(waits.index(max(waits)) + 1) % len(slots)]
    last = slots[waits.index(max(waits))]
    gap = day + (last - first) % day
    assert gap == timedelta(hours=37, minutes=45)
    text = (ROOT / "infra/modules/bootstrap/promotion.tf").read_text()
    (bound,) = re.findall(r"^\s*promotion_bound_hours\s*=\s*(\d+)$", text, re.MULTILINE)
    assert int(bound) == gap // timedelta(hours=1) + 1
    assert "evaluation_periods  = local.promotion_bound_hours" in text
    assert "datapoints_to_alarm = local.promotion_bound_hours" in text


def _cron_slots(cron: str) -> tuple[list[int], list[int]]:
    """The minutes and the hours of a cron of the form `*/N H * * *` or `*/N H-H * * *`."""
    minutes, hours, *rest = cron.split()
    assert rest == ["*", "*", "*"] and minutes.startswith("*/"), cron
    low, _, high = hours.partition("-")
    return list(range(0, 60, int(minutes[2:]))), list(range(int(low), int(high or low) + 1))


def test_the_session_hours_follow_the_host_s_timers() -> None:
    # The host's timers start and stop the run on these days, in this zone, at these times.
    assert SCRIPT.SESSION_TIMER == ExchangeTime(time(9, 0))
    assert SCRIPT.SESSION_STOP == ExchangeTime(time(17, 30))
    zone = str(SCRIPT.NEW_YORK)
    assert timer_calendar() == f"Mon..Fri *-*-* 09:00:00 {zone}"
    assert stop_calendar() == f"Mon..Fri *-*-* 17:30:00 {zone}"


def test_a_clock_with_no_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="zone"):
        SCRIPT.in_session_hours(datetime(2026, 12, 7, 15, 0))


def test_a_run_inside_paper_s_session_hours_reaches_nothing(monkeypatch, capsys) -> None:
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT)):
        monkeypatch.setenv(name, value)

    def no_head(repo: str, commit: str) -> bool:
        raise AssertionError("a run inside session hours asked GitHub for main's head")

    def no_client(name: str) -> None:
        raise AssertionError(f"a run inside session hours made a {name} client")

    monkeypatch.setattr(SCRIPT, "runs_main_head", no_head)
    monkeypatch.setattr(SCRIPT, "_client", no_client)
    monday_noon = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)
    # A dispatch fails, so the owner sees why.
    for event in ("workflow_dispatch", None):
        if event is None:
            monkeypatch.delenv("EVENT", raising=False)
        else:
            monkeypatch.setenv("EVENT", event)
        assert SCRIPT.main([REPO], now=lambda: monday_noon) == 1
        out = capsys.readouterr().out
        assert "::error::the run falls inside paper's session hours, 09:00 to 17:30" in out
        assert "Dispatch it again after 17:30." in out
    # A scheduled run there, delayed or re-run, passes with a notice, since the night's other
    # slots run.
    monkeypatch.setenv("EVENT", "schedule")
    assert SCRIPT.main([REPO], now=lambda: monday_noon) == 0
    out = capsys.readouterr().out
    assert "::notice::this scheduled run started inside paper's session hours" in out


class _Monday(datetime):
    """A clock that reads Monday noon in New York, and naive noon where asked for no zone."""

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        if tz is None:
            return datetime(2026, 12, 7, 12, 0)
        return datetime(2026, 12, 7, 17, 0, tzinfo=UTC).astimezone(tz)


def test_main_reads_the_real_clock_by_default(monkeypatch, capsys) -> None:
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT)):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("EVENT", "workflow_dispatch")

    def no_head(repo: str, commit: str) -> bool:
        raise AssertionError("a run inside session hours asked GitHub for main's head")

    monkeypatch.setattr(SCRIPT, "runs_main_head", no_head)
    monkeypatch.setattr(SCRIPT, "datetime", _Monday)
    assert SCRIPT.main([REPO]) == 1
    assert "inside paper's session hours" in capsys.readouterr().out


def test_a_run_that_reaches_its_writes_inside_session_hours_waits(world: World, capsys) -> None:
    monday_nine = datetime(2026, 12, 7, 14, 0, tzinfo=UTC)
    job = world.job()
    job.now = lambda: monday_nine
    assert job() == 0
    out = capsys.readouterr().out
    assert "step 9 of 10 waits" in out and "session hours began while the run read" in out
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))
    assert _pin(world) is None and world.pins == [] and world.reports == [None]


def test_a_run_whose_pin_write_falls_inside_session_hours_waits(world: World, capsys) -> None:
    # The record is written at 08:59:59 and the pin is due at 09:00, so only the record lands,
    # and the next run outside the session goes on from it.
    clock = iter([NOW, datetime(2026, 12, 7, 13, 59, 59, tzinfo=UTC)])
    job = world.job()
    job.now = lambda: next(clock, datetime(2026, 12, 7, 14, 0, tzinfo=UTC))
    assert job() == 0
    assert "step 10 of 10 waits" in capsys.readouterr().out
    assert json.loads(world.paper.get(promotion_record_key(DIGEST)))["digest"] == DIGEST
    assert _pin(world) is None and world.reports == [None]
    assert world.promote() == 0
    assert _pin(world) == DIGEST


def test_a_run_outside_paper_s_session_hours_goes_on_to_the_head_check(monkeypatch) -> None:
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT)):
        monkeypatch.setenv(name, value)
    asked: list[tuple[str, str]] = []

    def head(repo: str, commit: str) -> bool:
        asked.append((repo, commit))
        return False

    monkeypatch.setattr(SCRIPT, "runs_main_head", head)
    sunday = datetime(2026, 12, 6, 19, 40, tzinfo=UTC)
    assert SCRIPT.main([REPO], now=lambda: sunday) == 1
    assert asked == [(REPO, COMMIT)]


def test_the_apply_check_names_each_job_it_requires(world: World) -> None:
    assert SCRIPT.APPLY_JOBS == ("tofu apply (paper)",)
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.jobs = [
        {"name": "tofu apply (paper)", "status": "completed", "conclusion": "success"},
        {"name": "something else", "status": "completed", "conclusion": "failure"},
    ]
    assert world.promote() == 0 and _pin(world) == DIGEST


# -- paper's VM job ------------------------------------------------------------------------


def test_the_vm_job_names_are_infra_yml_s() -> None:
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    names = {job["name"] for job in infra["jobs"].values()}
    assert {SCRIPT.VM_JOB, SCRIPT.VM_INPUTS_JOB, *SCRIPT.APPLY_JOBS} <= names
    assert infra["jobs"]["apply-paper-vm"]["name"] == SCRIPT.VM_JOB
    assert infra["jobs"]["paper-vm-inputs"]["name"] == SCRIPT.VM_INPUTS_JOB
    steps = [step.get("name") for step in infra["jobs"]["apply-paper-vm"]["steps"]]
    assert steps.count(SCRIPT.APPLY_STEP) == 1


def test_the_host_paths_are_what_the_vm_job_fetches_and_sends_to_it() -> None:
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    (step,) = [
        s
        for s in infra["jobs"]["apply-paper-vm"]["steps"]
        if s.get("name") == "Find the commit that last changed paper's host files"
    ]
    pathspec = re.search(r"git log -1 --format=%H -- ([^)]*)\)", step["run"])
    assert pathspec, step["run"]
    host = [p for p in SCRIPT.HOST_PATHS if p != ".ubuntu-version"]
    assert pathspec[1].split() == host
    assert ".ubuntu-version" in SCRIPT.HOST_PATHS
    # Every path is one that sends a change to the VM job, or a change the gate never sends
    # would refuse every promotion until the owner dispatched a run.
    spec = importlib.util.spec_from_file_location(
        "paper_vm_inputs", ROOT / "infra" / "ci" / "paper_vm_inputs.py"
    )
    inputs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inputs)
    for path in SCRIPT.HOST_PATHS:
        assert inputs.read_by_the_plan(path + "a.service" if path.endswith("/") else path), path


def test_the_job_checks_out_the_whole_history() -> None:
    (job,) = _promote_job()["jobs"].values()
    (checkout,) = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout["with"]["fetch-depth"] == 0


class Repo:
    """A git repository of main's history, which the step compares with real git."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "test")
        self._git("config", "commit.gpgsign", "false")
        self.first = self.commit({
            "host/ithildin_host.py": "host\n", "host/ithildin_provision.py": "provision\n",
            "host/paper/ithildin-session.service": "session\n", ".ubuntu-version": "26.04\n",
            ".github/workflows/infra.yml": "on: push\n", "src/app.py": "app\n",
            "infra/shadow/main.tf": "shadow\n",
        })  # fmt: skip

    def _git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.path), *args], check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.path / name).write_text(text)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "a merge")
        return self._git("rev-parse", "HEAD")

    def git(self, args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.path), *args], check=False, capture_output=True, text=True
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    (tmp_path / "repo").mkdir()
    return Repo(tmp_path / "repo")


def _digest_of(world: World, repo: Repo, commit: str) -> None:
    """Make `commit` the digest's commit, with real git behind the step."""
    world.commit = commit
    world.shadow = FolderStore(world.tmp / "shadow-of-the-commit")
    write_session(world.shadow)
    write_deploy(world.shadow, commit=commit)
    write_shadow_pin(world.shadow)
    world.git = repo.git


def _built(world: World, *runs: tuple[dict, list[dict]]) -> None:
    """infra.yml's runs, newest first, each with its jobs."""
    world.vm_runs = [run for run, _ in runs]
    world.vm_jobs = {run["id"]: jobs for run, jobs in runs}


def _refused(world: World, capsys, *said: str) -> str:
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert "step 7 of 10 refused, for check-failed" in out, out
    assert all(s in out for s in said), out
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None
    return out


def _waits(world: World, capsys, *said: str) -> None:
    assert world.promote() == 0
    out = capsys.readouterr().out
    assert "step 7 of 10 waits" in out, out
    assert all(s in out for s in said), out
    assert world.reports == [None] and _pin(world) is None


def _passes(world: World, capsys) -> None:
    assert world.promote() == 0
    out = capsys.readouterr().out
    assert "10 of 10 steps passed" in out, out
    assert _pin(world) == DIGEST


PASSED = [GATE_PASSED, _vm("completed", "success")]


@pytest.mark.parametrize("form", ["no-infra-run", "vm-job-skipped"])
def test_a_host_change_unapplied_refuses_a_later_digest_until_a_vm_job_passes(
    world: World, repo: Repo, capsys, form: str
) -> None:
    # Merge A changes paper's host files, and its paper VM job has not run yet.
    a = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    a_run = (_infra_run(2, a), [GATE_PASSED, _vm("waiting")])
    if form == "no-infra-run":
        # Merge B changes only src/, so it starts no infra.yml run.
        b = repo.commit({"src/app.py": "app, changed\n"})
        runs = [a_run]
    else:
        # Merge B changes a file paper's VM does not read, so its paper VM job is skipped.
        b = repo.commit({"infra/shadow/main.tf": "shadow, changed\n"})
        runs = [(_infra_run(3, b), [GATE_PASSED, _vm("completed", "skipped")]), a_run]
    _digest_of(world, repo, b)
    _built(world, *runs, (_infra_run(1, repo.first), PASSED))
    _refused(world, capsys, f"host files of {repo.first}", "run 2's tofu apply (paper VM) job")
    # The owner dispatches main's head, and its paper VM job passes.
    _built(world, (_infra_run(4, b, "workflow_dispatch"), PASSED), *runs)
    world.reports.clear()
    _passes(world, capsys)


def test_paper_s_vm_ahead_of_the_digest_waits(world: World, repo: Repo, capsys) -> None:
    d = repo.first
    later = repo.commit({"host/ithildin_host.py": "host, changed\n"})
    _digest_of(world, repo, d)
    _built(world, (_infra_run(2, later), PASSED), (_infra_run(1, d), PASSED))
    _waits(world, capsys, f"host files of {later}, a later commit")


@pytest.mark.parametrize("status", ["queued", "in_progress", "pending", "requested"])
def test_a_vm_apply_in_flight_waits(world: World, repo: Repo, capsys, status: str) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world, (_infra_run(2, d), [GATE_PASSED, _vm(status)]), (_infra_run(1, repo.first), PASSED)
    )
    _waits(world, capsys, "run 2's tofu apply (paper VM) job, attempt 1 has not finished")


def test_a_vm_job_not_listed_yet_waits(world: World, repo: Repo, capsys) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    running = {**GATE_PASSED, "status": "in_progress", "conclusion": None}
    _built(
        world,
        (_infra_run(2, d, status="in_progress"), [running]),
        (_infra_run(1, repo.first), PASSED),
    )
    _waits(world, capsys, "run 2's tofu apply (paper VM) job, which GitHub does not list yet,")


def test_a_vm_job_that_waits_for_the_owner_refuses_and_names_it(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(2, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(1, repo.first), PASSED),
    )
    _refused(
        world,
        capsys,
        "run 2's tofu apply (paper VM) job, attempt 1,"
        " which waits on a protection rule of the `paper-vm` environment",
    )


def _failed_in_rollout(attempt: int = 1) -> dict:
    return _vm("completed", "failure", attempt, apply="success")


def _refused_as_not_head(attempt: int = 1) -> dict:
    return _vm("completed", "failure", attempt, apply="skipped")


@pytest.mark.parametrize(
    "attempts",
    [[_failed_in_rollout()], [_refused_as_not_head(2), _failed_in_rollout(1)]],
    ids=["failed-in-its-rollout", "then-a-re-run-refused-as-not-main-s-head"],
)
def test_a_vm_job_that_failed_after_apply_started_refuses_even_where_the_files_match(
    world: World, repo: Repo, capsys, attempts: list[dict]
) -> None:
    host = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    # V is the host change's run, so V's host files equal D's.
    _built(
        world,
        (_infra_run(3, host, "workflow_dispatch"), [GATE_PASSED, *attempts]),
        (_infra_run(2, host), PASSED),
    )
    _refused(
        world,
        capsys,
        "run 3's tofu apply (paper VM) job, attempt 1 concluded failure",
        "after its Apply step started",
    )


def test_a_vm_job_refused_as_not_main_s_head_is_passed_over(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(2, d), [GATE_PASSED, _refused_as_not_head()]),
        (_infra_run(1, repo.first), PASSED),
    )
    _passes(world, capsys)


def test_a_rejected_vm_job_is_passed_over(world: World, repo: Repo, capsys) -> None:
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    rejected = {**_vm("completed", "failure"), "steps": []}
    _built(world, (_infra_run(2, d), [GATE_PASSED, rejected]), (_infra_run(1, repo.first), PASSED))
    _passes(world, capsys)


def test_a_ubuntu_release_unapplied_refuses(world: World, repo: Repo, capsys) -> None:
    d = repo.commit({".ubuntu-version": "26.10\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(2, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(1, repo.first), PASSED),
    )
    _refused(world, capsys, f"host files of {repo.first}, older than the digest's")


def test_an_infra_yml_change_unapplied_passes(world: World, repo: Repo, capsys) -> None:
    d = repo.commit({".github/workflows/infra.yml": "on: [push, workflow_dispatch]\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(2, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(1, repo.first), PASSED),
    )
    _passes(world, capsys)


def test_no_vm_job_that_ever_passed_refuses(world: World, capsys) -> None:
    _built(world)
    _refused(world, capsys, "no tofu apply (paper VM) job on main has passed")


def test_a_run_from_before_the_vm_job_stops_the_scan_and_refuses(world: World, capsys) -> None:
    # The run below it passed, yet the scan stops at the run that predates the job.
    tofu_fmt = {**GATE_PASSED, "name": "tofu fmt"}
    _built(world, (_infra_run(2, COMMIT), [tofu_fmt]), (_infra_run(1, COMMIT), PASSED))
    _refused(world, capsys, "since run 2, which predates it")


def test_a_re_run_that_passed_after_a_rollout_failure_passes(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    # GitHub's order of attempts is not relied on: the newest by run_attempt is read first.
    attempts = [_failed_in_rollout(1), _vm("completed", "success", 2)]
    _built(world, (_infra_run(2, d), [GATE_PASSED, *attempts]), (_infra_run(1, repo.first), PASSED))
    _passes(world, capsys)


def test_a_git_failure_refuses_as_a_read(world: World, repo: Repo, capsys) -> None:
    _digest_of(world, repo, "e" * 40)
    world.vm_runs = [_infra_run(1, repo.first)]
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert "step 7 of 10 refused, for read-failed" in out and "git could not compare" in out
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None
    # git's own words, which name the checkout, never reach the log.
    assert "fatal" not in out and str(repo.path) not in out


def test_runs_of_other_events_and_branches_are_passed_over(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(5, d) | {"path": ".github/workflows/ci.yml"}, PASSED),
        (_infra_run(4, d, "pull_request"), PASSED),
        (_infra_run(3, d, branch="feature"), PASSED),
        (_infra_run(2, d, "schedule"), PASSED),
        (_infra_run(1, repo.first), PASSED),
    )
    _refused(world, capsys, f"host files of {repo.first}")
    assert not any(f"/runs/{n}/" in r for n in (5, 4, 3, 2) for r in world.api_reads)


def test_the_scan_reads_a_page_at_a_time_and_stops_at_the_passed_job(world: World) -> None:
    world.vm_runs = [_infra_run(n, COMMIT) for n in range(60, 0, -1)]
    world.vm_jobs = {n: [GATE_PASSED, _vm("completed", "skipped")] for n in range(60, 0, -1)}
    world.vm_jobs[35] = PASSED
    assert world.promote() == 0 and _pin(world) == DIGEST
    pages = [r for r in world.api_reads if "/workflows/" in r]
    assert [r.rsplit("=", 1)[1] for r in pages] == ["1", "2"]
    assert len(world.api_reads) == 2 + 26


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            subprocess.CompletedProcess([], 1, "", "gh: 502 MARKER"),
            "did not answer a read of infra.yml's runs",
        ),
        (_done(out="not json"), "not JSON"),
    ],
)
def test_a_read_of_github_that_fails_refuses(world: World, capsys, answer, said: str) -> None:
    run = world.run

    def answered(command: list[str]) -> subprocess.CompletedProcess:
        return answer if command[:2] == ["gh", "api"] and len(command) == 3 else run(command)

    world.run = answered
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert "step 7 of 10 refused, for read-failed" in out and said in out
    # gh's own words never reach the log.
    assert "MARKER" not in out


# -- what a lens found GitHub or git can answer ------------------------------------------


def _with_steps(steps: object) -> dict:
    return {**_vm("completed", "failure"), "steps": steps}


@pytest.mark.parametrize(
    "attempt",
    [
        _vm("completed", "failure", apply="failure"),
        _vm("completed", "cancelled", apply="cancelled"),
        _with_steps([{"name": "Plan", "status": "completed", "conclusion": "failure"}]),
        _with_steps([{"name": "Apply", "status": "completed", "conclusion": "success"}] * 2),
        _with_steps(None),
        {k: v for k, v in _vm("completed", "failure", apply="success").items() if k != "steps"},
    ],
    ids=["apply-failed", "apply-cancelled", "no-apply-step", "two-apply-steps", "steps-null",
         "no-steps-key"],
)  # fmt: skip
def test_an_attempt_whose_apply_step_may_have_run_refuses(
    world: World, repo: Repo, capsys, attempt: dict
) -> None:
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    _built(world, (_infra_run(2, d), [GATE_PASSED, attempt]), (_infra_run(1, repo.first), PASSED))
    _refused(world, capsys, "after its Apply step started")


def test_an_attempt_with_its_apply_step_not_started_is_passed_over(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    pending = _with_steps([{"name": "Apply", "status": "pending", "conclusion": None}])
    _built(world, (_infra_run(2, d), [GATE_PASSED, pending]), (_infra_run(1, repo.first), PASSED))
    _passes(world, capsys)


def _read_failed(world: World, capsys, said: str) -> None:
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert "step 7 of 10 refused, for read-failed" in out and said in out, out
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


@pytest.mark.parametrize("count", [None, 0, "2", True])
def test_an_attempt_with_no_attempt_number_refuses(world: World, capsys, count) -> None:
    attempt = {**_vm("completed", "success"), "run_attempt": count}
    if count is None:
        del attempt["run_attempt"]
    _built(world, (_infra_run(1, COMMIT), [GATE_PASSED, attempt]))
    _read_failed(world, capsys, "no attempt number")


def test_a_failed_re_run_with_no_attempt_number_never_hides_behind_its_first_attempt(
    world: World, capsys
) -> None:
    rerun = {k: v for k, v in _failed_in_rollout(2).items() if k != "run_attempt"}
    _built(world, (_infra_run(1, COMMIT), [GATE_PASSED, _vm("completed", "success", 1), rerun]))
    _read_failed(world, capsys, "no attempt number")


def test_a_run_with_more_jobs_than_a_page_is_read_whole(world: World, capsys) -> None:
    # A run re-run often lists over 100 jobs, and here its failed rollout is on the second page.
    others = [
        {"name": f"job {n}", "status": "completed", "conclusion": "success"} for n in range(100)
    ]
    _built(
        world,
        (_infra_run(2, COMMIT), [*others, GATE_PASSED, _failed_in_rollout(5)]),
        (_infra_run(1, COMMIT), PASSED),
    )
    _refused(world, capsys, "attempt 5 concluded failure after its Apply step started")
    assert any(r.endswith("/runs/2/jobs?filter=all&per_page=100&page=2") for r in world.api_reads)


@pytest.mark.parametrize("count", [5, 1])
def test_a_jobs_list_short_of_or_past_its_count_refuses(world: World, capsys, count: int) -> None:
    world.job_counts[1] = count
    _read_failed(world, capsys, "jobs holds 2, not its count")


@pytest.mark.parametrize("status", ["unknown", None])
def test_an_attempt_with_a_status_the_step_cannot_read_refuses(
    world: World, capsys, status
) -> None:
    _built(
        world,
        (_infra_run(2, COMMIT), [GATE_PASSED, _vm(status)]),
        (_infra_run(1, COMMIT), PASSED),
    )
    _read_failed(world, capsys, "has a status the step cannot read")


@pytest.mark.parametrize("status", [*SCRIPT.IN_FLIGHT, "waiting"])
def test_a_run_still_running_that_lists_no_job_yet_waits(
    world: World, repo: Repo, capsys, status: str
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world, (_infra_run(2, d, status=status), [GATE_PASSED]), (_infra_run(1, repo.first), PASSED)
    )
    _waits(
        world,
        capsys,
        "run 2's tofu apply (paper VM) job, which GitHub does not list yet, has not finished",
    )


def test_a_finished_run_listing_the_gate_and_no_vm_job_refuses(world: World, capsys) -> None:
    _built(world, (_infra_run(2, COMMIT), [GATE_PASSED]), (_infra_run(1, COMMIT), PASSED))
    _read_failed(world, capsys, "lists paper VM inputs with no tofu apply (paper VM) job")


@pytest.mark.parametrize("answer", [{}, {"workflow_runs": None}, []])
def test_a_runs_answer_with_no_list_refuses(world: World, capsys, answer) -> None:
    world.api = lambda path: answer
    _read_failed(world, capsys, "holds no list of infra.yml's runs")


def test_a_merge_base_that_fails_refuses_as_a_read(world: World, repo: Repo, capsys) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(world, (_infra_run(1, repo.first), PASSED))

    def git(args: list[str]) -> subprocess.CompletedProcess:
        # The check that V is on main's history answers. The one that compares V with D fails.
        if args[:2] == ["merge-base", "--is-ancestor"] and args[3] != "HEAD":
            return _done(128)
        return repo.git(args)

    world.git = git
    _read_failed(world, capsys, "git could not say whether")


def test_a_passed_vm_job_off_main_s_history_refuses(world: World, repo: Repo, capsys) -> None:
    # A tag named `main` runs infra.yml with `main` as its branch, from a commit off `main`.
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    repo._git("checkout", "-q", "-b", "elsewhere")
    tag = repo.commit({"infra/shadow/main.tf": "a job that passes with no approval\n"})
    repo._git("checkout", "-q", "main")
    _digest_of(world, repo, d)
    _built(world, (_infra_run(2, tag), PASSED), (_infra_run(1, repo.first), PASSED))
    _refused(world, capsys, f"ran on {tag}, not on main's history")


@pytest.mark.parametrize("where", ["digest", "run"])
@pytest.mark.parametrize("value", ["--output=x" + "0" * 30, "g" * 40, "A" * 40])
def test_a_commit_id_git_could_read_as_an_option_refuses_before_git_runs(
    world: World, capsys, where: str, value: str
) -> None:
    called: list[list[str]] = []
    world.git = lambda args: called.append(args) or _done()
    if where == "digest":
        world.commit = value
        world.shadow = FolderStore(world.tmp / "shadow-of-the-commit")
        write_session(world.shadow)
        write_deploy(world.shadow, commit=value)
        write_shadow_pin(world.shadow)
    else:
        world.vm_runs = [_infra_run(1, value)]
    assert world.promote() == 1
    assert "refused, for read-failed" in capsys.readouterr().out
    assert called == [] and _pin(world) is None


def test_the_newest_waiting_and_running_jobs_are_the_ones_named(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(5, d), [GATE_PASSED, _vm("pending")]),
        (_infra_run(4, d), [GATE_PASSED, _vm("queued")]),
        (_infra_run(3, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(2, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(1, repo.first), PASSED),
    )
    # A job queued behind one that waits on a protection rule waits on it too, and the line says so.
    _waits(
        world,
        capsys,
        "run 5's tofu apply (paper VM) job, attempt 1 has not finished, "
        "behind run 3's tofu apply (paper VM) job, attempt 1, which waits",
    )


# -- round 2's cases -------------------------------------------------------------------------

HOST_FILE = {
    "host/ithildin_host.py": "host/ithildin_host.py",
    "host/ithildin_provision.py": "host/ithildin_provision.py",
    "host/paper/": "host/paper/ithildin-session.service",
    ".ubuntu-version": ".ubuntu-version",
}


def test_every_host_path_has_a_file_the_next_test_changes() -> None:
    assert set(HOST_FILE) == set(SCRIPT.HOST_PATHS)


@pytest.mark.parametrize("path", SCRIPT.HOST_PATHS)
def test_a_change_to_any_one_host_path_unapplied_refuses(
    world: World, repo: Repo, capsys, path: str
) -> None:
    d = repo.commit({HOST_FILE[path]: "changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(2, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(1, repo.first), PASSED),
    )
    _refused(world, capsys, f"host files of {repo.first}, older than the digest's")


def test_a_git_failure_on_the_main_history_check_refuses_as_a_read(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(world, (_infra_run(1, repo.first), PASSED))
    called: list[list[str]] = []

    def git(args: list[str]) -> subprocess.CompletedProcess:
        called.append(args)
        if args[:2] == ["merge-base", "--is-ancestor"] and args[3] == "HEAD":
            return _done(128)
        return repo.git(args)

    world.git = git
    _read_failed(world, capsys, f"git could not say whether {repo.first} is on main's history")
    assert [a[0] for a in called] == ["merge-base"]


def test_a_jobs_list_that_repeats_past_its_count_refuses_within_a_few_reads(
    world: World, capsys
) -> None:
    # GitHub answering every page with the same jobs would never reach a count above them.
    answer = {"total_count": 5, "jobs": [GATE_PASSED, _vm("completed", "success")]}
    reads: list[str] = []
    runs = {"workflow_runs": [_infra_run(1, COMMIT)]}

    def api(path: str) -> dict:
        reads.append(path)
        assert len(reads) < 10, "the step reads a run's jobs without end"
        return answer if "/jobs?" in path else runs

    world.api = api
    _read_failed(world, capsys, "jobs holds 6, not its count 5")
    assert len(reads) == 4


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"jobs": None, "total_count": 2},
        {"jobs": [GATE_PASSED], "total_count": None},
        {"jobs": [GATE_PASSED], "total_count": "1"},
        {"jobs": [GATE_PASSED], "total_count": True},
        [],
    ],
    ids=["empty", "no-list", "no-count", "count-text", "count-bool", "not-a-mapping"],
)
def test_a_jobs_answer_with_no_list_or_count_refuses(world: World, capsys, answer) -> None:
    runs = {"workflow_runs": [_infra_run(1, COMMIT)]}
    world.api = lambda path: answer if "/jobs?" in path else runs
    _read_failed(world, capsys, "GitHub's list of run 1's jobs cannot be read")


def test_a_failed_read_of_a_run_s_jobs_names_the_jobs(world: World, capsys) -> None:
    runs = json.dumps({"workflow_runs": [_infra_run(1, COMMIT)]})
    real = world.run

    def run(command: list[str]) -> subprocess.CompletedProcess:
        if command[:2] == ["gh", "api"] and len(command) == 3:
            return _done(1) if "/jobs?" in command[2] else _done(out=runs)
        return real(command)

    world.run = run
    _read_failed(world, capsys, "GitHub's API did not answer a read of a run's jobs")


def test_the_refusal_names_the_newest_attempt_that_failed_before_apply(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(3, d), [GATE_PASSED, _refused_as_not_head()]),
        (_infra_run(2, d), [GATE_PASSED, _refused_as_not_head()]),
        (_infra_run(1, repo.first), PASSED),
    )
    out = _refused(
        world,
        capsys,
        "the newest paper VM job since is run 3's tofu apply (paper VM) job, attempt 1, "
        "which concluded failure before Apply",
    )
    assert "run 2's" not in out


def test_a_job_running_after_one_that_failed_before_apply_waits_behind_nothing(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(3, d), [GATE_PASSED, _vm("in_progress")]),
        (_infra_run(2, d), [GATE_PASSED, _refused_as_not_head()]),
        (_infra_run(1, repo.first), PASSED),
    )
    _waits(world, capsys, "run 3's tofu apply (paper VM) job, attempt 1 has not finished.")


def test_the_newest_run_with_no_vm_job_listed_yet_is_the_one_named(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(3, d, status="in_progress"), [GATE_PASSED]),
        (_infra_run(2, d, status="queued"), []),
        (_infra_run(1, repo.first), PASSED),
    )
    _waits(world, capsys, "run 3's tofu apply (paper VM) job, which GitHub does not list yet,")


@pytest.mark.parametrize("status", ["unknown", None, "action_required"])
def test_a_run_with_no_vm_job_and_a_status_the_step_cannot_read_refuses(
    world: World, capsys, status
) -> None:
    _built(world, (_infra_run(2, COMMIT, status=status), []), (_infra_run(1, COMMIT), PASSED))
    _read_failed(world, capsys, "run 2 has a status the step cannot read")


@pytest.mark.parametrize(
    ("conclusion", "said"),
    [
        ("startup_failure", "run 2 has finished, concluded startup_failure, and lists no jobs"),
        ("cancelled", "run 2 has finished, concluded cancelled, and lists no jobs"),
        (None, "run 2 has finished with no conclusion and lists no jobs"),
    ],
)
def test_a_finished_run_that_lists_no_jobs_refuses(
    world: World, capsys, conclusion: str | None, said: str
) -> None:
    # A run cancelled before its jobs start lists none, and so would an answer that lost them.
    stopped = {**_infra_run(2, COMMIT), "conclusion": conclusion}
    _built(world, (stopped, []), (_infra_run(1, COMMIT), PASSED))
    _read_failed(world, capsys, said)


def test_an_apply_step_still_queued_is_passed_over(world: World, repo: Repo, capsys) -> None:
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    queued = _with_steps([{"name": "Apply", "status": "queued", "conclusion": None}])
    _built(world, (_infra_run(2, d), [GATE_PASSED, queued]), (_infra_run(1, repo.first), PASSED))
    _passes(world, capsys)


def test_main_s_history_is_read_from_the_head_the_run_checked_out(
    world: World, repo: Repo, capsys
) -> None:
    # The checkout's HEAD holds V, but the head the run names does not, and that one decides.
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    _built(world, (_infra_run(1, d), PASSED))
    world.head = repo.first
    _refused(world, capsys, f"ran on {d}, not on main's history")


def test_a_wait_behind_a_protection_rule_names_the_waiting_job_past_a_newer_failed_one(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(4, d), [GATE_PASSED, _vm("queued")]),
        (_infra_run(3, d), [GATE_PASSED, _refused_as_not_head()]),
        (_infra_run(2, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(1, repo.first), PASSED),
    )
    _waits(
        world,
        capsys,
        "run 4's tofu apply (paper VM) job, attempt 1 has not finished, "
        "behind run 2's tofu apply (paper VM) job, attempt 1, which waits",
    )


def test_the_refusal_names_a_newer_failed_job_over_an_older_one_that_waits(
    world: World, repo: Repo, capsys
) -> None:
    d = repo.commit({"host/paper/ithildin-session.service": "session, changed\n"})
    _digest_of(world, repo, d)
    _built(
        world,
        (_infra_run(3, d), [GATE_PASSED, _refused_as_not_head()]),
        (_infra_run(2, d), [GATE_PASSED, _vm("waiting")]),
        (_infra_run(1, repo.first), PASSED),
    )
    out = _refused(
        world,
        capsys,
        "the newest paper VM job since is run 3's tofu apply (paper VM) job, attempt 1, "
        "which concluded failure before Apply",
    )
    assert "run 2's" not in out


# -- a passed attempt that applied nothing -------------------------------------------


def _waited() -> dict:
    """A paper VM attempt that skipped its apply and passed, as one that waited for a window."""
    return {
        **_vm("completed", "success"),
        "steps": [
            {"name": "Check the window between sessions", "status": "completed",
             "conclusion": "success"},
            {"name": "Apply", "status": "completed", "conclusion": "skipped"},
            {"name": "Wait for the next window", "status": "completed", "conclusion": "success"},
        ],
    }  # fmt: skip


def test_a_passed_vm_attempt_that_applied_nothing_never_names_the_vms_commit(
    world: World, repo: Repo, capsys
) -> None:
    # The digest's own attempt applied nothing, so the VM still runs the first commit's files, which
    # match the digest's: the run passes on run 1, never reading run 2 as the VM's build.
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    _built(world, (_infra_run(2, d), [GATE_PASSED, _waited()]), (_infra_run(1, repo.first), PASSED))
    assert world.promote() == 0
    out = capsys.readouterr().out
    assert f"pass: paper's VM, built from {repo.first}," in out, out


@pytest.mark.parametrize(
    "steps",
    [
        None,
        [],
        [{"name": "Plan", "status": "completed", "conclusion": "success"}],
        [{"name": "Apply", "status": "queued", "conclusion": None}],
        [{"name": "Apply", "status": "in_progress", "conclusion": None}],
        [{"name": "Apply", "status": "completed", "conclusion": "success"}] * 2,
    ],
)
def test_a_passed_vm_attempt_that_does_not_say_what_its_apply_did_refuses(
    world: World, repo: Repo, capsys, steps
) -> None:
    # Passing over it would judge the digest against host files an older run put on the VM.
    d = repo.commit({"src/app.py": "app, changed\n"})
    _digest_of(world, repo, d)
    unsaid = {**_vm("completed", "success"), "steps": steps}
    _built(world, (_infra_run(2, d), [GATE_PASSED, unsaid]), (_infra_run(1, repo.first), PASSED))
    assert world.promote() != 0
    assert "does not say whether its Apply step ran" in capsys.readouterr().out


# -- shadow's pin names the release, with a sample open or not, for #693 and #910 -----------


def _shadow_ahead(world: World, **session) -> None:
    """Shadow whose newest finished session ran OLDER, and whose pin names DIGEST after it."""
    world.shadow = FolderStore(world.tmp / "ahead")
    write_session(world.shadow, release=OLDER, **session)
    write_deploy(world.shadow, OLDER)
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)


BOTH = pytest.mark.parametrize("sample", [True, False], ids=["sample-open", "no-sample"])


@BOTH
def test_shadow_s_pin_promotes_with_no_session_on_it(world: World, capsys, sample: bool) -> None:
    world.sample = sample
    # The newest finished session ran OLDER, and the run takes the pin's DIGEST.
    _shadow_ahead(world)
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["digest"] == DIGEST and record["commit"] == COMMIT
    assert len(record["replay_owed"]) == sample
    assert _pin(world) == DIGEST and world.reports == [None] and world.samples_asked == 1
    assert "10 of 10 steps passed" in capsys.readouterr().out


@BOTH
def test_a_shadow_with_no_finished_session_promotes(world: World, sample: bool) -> None:
    world.sample = sample
    world.shadow = FolderStore(world.tmp / "bare")
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    assert _pin(world) == DIGEST and world.reports == [None]


def test_a_difference_in_a_run_with_no_stop_holds_the_digest(world: World, capsys) -> None:
    # The run was lost after its comparison stored a difference.
    lost = "2026-12-02"
    world.shadow = FolderStore(world.tmp / "lost")
    write_session(world.shadow)
    before = AT - timedelta(days=1)
    write_session(world.shadow, run=lost, at=before, end=Compared.DIFFERS, lost_run=True)
    write_deploy(world.shadow, at="2026-12-01T14:00:00Z")
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    assert _pin(world) is None and world.reports == [None]
    out = capsys.readouterr().out
    assert "step 3 of 10 waits" in out and f"session {lost}" in out


# -- with a registered sample open on paper, for #910 ----------------------------------------


def _paper_on_older(world: World) -> None:
    """Paper runs OLDER, built from an earlier commit, and shadow's pin names DIGEST."""
    write_deploy(world.shadow, OLDER, commit="b" * 40)
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    world.pins.clear()


def test_4_an_open_sample_takes_the_release_and_is_owed_its_replay(world: World, capsys) -> None:
    _paper_on_older(world)
    plant_sample(world.paper)
    world.samples_read = True
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == DIGEST
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["replay_owed"] == [
        {"registration": "chan-1", "why": "it has opened and has not ended"}
    ]
    out = capsys.readouterr().out
    assert "chan-1" not in out and "10 of 10 steps passed" in out


def _output(world: World, capsys, code: int) -> str:
    """The whole of what one run prints, which ends with `code`."""
    capsys.readouterr()
    assert world.promote() == code
    return "".join(capsys.readouterr())


def _with_no_sample(tmp: Path, capsys) -> str:
    """The whole of what a run that gives paper the release prints with no sample open."""
    world = World(tmp)
    _paper_on_older(world)
    world.samples_read = True
    return _output(world, capsys, 0)


def _first_run(world: World) -> None:
    pass


def _pin_write_fails(world: World) -> None:
    world.pin_fails = True


def _goes_on_from_its_record(world: World) -> None:
    world.pin_fails = True
    world.promote()
    world.pin_fails = False


def _already_taken(world: World) -> None:
    world.promote()


def _report_fails(world: World) -> None:
    class Failing(list):
        def append(self, reason: Reason | None) -> None:
            raise OSError("CloudWatch did not answer")

    world.reports = Failing()


def _record_is_refused(world: World) -> None:
    class Refusing(FolderStore):
        def create(self, key: str, data: bytes, sha256: str) -> str:
            raise StoreUnavailable(key, "503 SlowDown")

    world.paper = Refusing(world.tmp / "paper")


def _record_of_another_digest(world: World) -> None:
    """The record of another digest lands on the key after the run's own reads."""

    class Raced(FolderStore):
        def create(self, key: str, data: bytes, sha256: str) -> str:
            other = json.dumps({"digest": OLDER}).encode()
            super().create(key, other, sha256_of(other))
            return super().create(key, data, sha256)

    world.paper = Raced(world.tmp / "paper")


def _record_raises(world: World) -> None:
    class Raising(FolderStore):
        def create(self, key: str, data: bytes, sha256: str) -> str:
            raise RuntimeError("no answer of the store's own")

    world.paper = Raising(world.tmp / "paper")


def _hours_begin_before_the_pin(world: World) -> None:
    clock = iter([NOW, NOW])
    world.now = lambda: next(clock, datetime(2026, 12, 7, 14, 0, tzinfo=UTC))


def _a_session_differs(world: World) -> None:
    _only_session(world, end=Compared.DIFFERS)
    write_deploy(world.shadow, OLDER, commit="b" * 40)
    write_shadow_pin(world.shadow)


@pytest.mark.parametrize(
    ("before", "code", "end"),
    [
        (_first_run, 0, "10 of 10 steps passed"),
        (_pin_write_fails, 1, "step 10 of 10 refused"),
        (_goes_on_from_its_record, 0, "10 of 10 steps passed"),
        (_hours_begin_before_the_pin, 0, "step 10 of 10 waits"),
        (_already_taken, 0, "Nothing is written"),
        (_a_session_differs, 0, "step 3 of 10 waits"),
        (_block_paper, 1, "step 8 of 10 refused"),
        (_pause, 1, "step 8 of 10 refused"),
        (_report_fails, 1, "could not report"),
        (_record_is_refused, 1, "could not be created"),
        (_record_of_another_digest, 1, "kept for the digest names another digest"),
        (_record_raises, 1, "raised RuntimeError"),
    ],
)
def test_a_run_prints_the_same_with_a_sample_open_or_not(
    tmp_path: Path, capsys, before, code: int, end: str
) -> None:
    # The log is public, so a line or a count that came and went would date the sample.
    printed = []
    for name in ("none", "open"):
        world = World(tmp_path / name)
        _paper_on_older(world)
        if name == "open":
            plant_sample(world.paper)
        world.samples_read = True
        before(world)
        printed.append(_output(world, capsys, code))
    assert printed[0] == printed[1] and end in printed[0]
    line = "pass: the record in paper's bucket names any replay the release owes\n"
    assert (line in printed[0]) is ("pass: the promotion record exists\n" in printed[0])


def test_a_failed_pin_write_prints_the_same_with_a_sample_s_record_unread(
    tmp_path: Path, capsys
) -> None:
    printed = []
    for name in ("none", "unread"):
        world = World(tmp_path / name)
        _paper_on_older(world)
        if name == "unread":
            _bad_opening(world)
        world.samples_read = world.pin_fails = True
        printed.append(_output(world, capsys, 1))
    assert printed[0] == printed[1]


def test_4_a_sample_that_ended_is_owed_nothing(world: World) -> None:
    _paper_on_older(world)
    plant_sample(world.paper, ended=True)
    world.samples_read = True
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == DIGEST
    assert json.loads(world.paper.get(promotion_record_key(DIGEST)))["replay_owed"] == []


# What a run says of a kept promotion record that leaves out a replay it owes, in full.
_KEPT = (
    "::error::step 9 of 10 refused, for check-failed. It requires that the promotion record "
    "exists, but the digest's promotion record in paper's bucket is an earlier run's and needs "
    "the owner. Give paper the digest with `ithildin pin set`, which writes a record of its "
    "own.\n8 of 10 steps passed. Paper keeps its pin.\n"
)


def _kept(world: World, capsys) -> str:
    """The whole output of a run that refuses such a record."""
    passed = _with_no_sample(world.tmp / "none", capsys).partition("pass: the record in paper")[0]
    return passed + _KEPT


def _bad_opening(world: World) -> None:
    _put(world.paper, sample_opened_key("paper1", "chan-2"), b"{")


def _unlisted_samples(world: World) -> None:
    class Unlisting(FolderStore):
        def list(self, prefix: str, after: str | None = None):
            if prefix.startswith("accounts/paper1/samples/"):
                raise StoreUnavailable(prefix, "503 SlowDown")
            return super().list(prefix, after)

    world.paper = Unlisting(world.tmp / "paper")


@pytest.mark.parametrize(
    ("breaks", "beside", "owed"),
    [
        (_bad_opening, False, ["chan-2"]),
        (_bad_opening, True, ["chan-1", "chan-2"]),
        (_unlisted_samples, False, [""]),
    ],
    ids=["alone", "beside-one-that-reads", "not-listed"],
)
def test_a_sample_whose_record_cannot_be_read_pages_and_holds_no_release(
    world: World, capsys, breaks, beside: bool, owed: list[str]
) -> None:
    _paper_on_older(world)
    if beside:
        plant_sample(world.paper)
    breaks(world)
    world.samples_read = True
    out = _output(world, capsys, 1)
    # Paper has the release, its record owes the replay, and the run reports the failed read.
    assert world.reports == [Reason.READ_FAILED] and _pin(world) == DIGEST
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert [one["registration"] for one in record["replay_owed"]] == owed
    assert out == _with_no_sample(world.tmp / "none", capsys) + (
        "::error::a record in paper's bucket could not be read and needs the owner, so the run "
        "reports read-failed. Paper has the release, and its promotion record names the replay it "
        "may owe.\n"
    )


def test_a_sample_that_opens_while_the_run_reads_is_owed_the_replay(
    world: World, monkeypatch
) -> None:
    _paper_on_older(world)
    world.samples_read = True
    job = world.job()
    not_blocked = job.not_blocked

    def read_then_open() -> None:
        not_blocked()
        plant_sample(world.paper, "chan-2")

    monkeypatch.setattr(job, "not_blocked", read_then_open)
    assert job() == 0 and world.reports == [None] and _pin(world) == DIGEST
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert [one["registration"] for one in record["replay_owed"]] == ["chan-2"]


def test_a_release_whose_pin_write_failed_goes_on_from_its_own_record(world: World) -> None:
    _paper_on_older(world)
    world.pin_fails = True
    assert world.promote() == 1 and _pin(world) == OLDER
    world.pin_fails = False
    assert world.promote() == 0 and _pin(world) == DIGEST


def test_a_kept_record_that_leaves_out_an_unread_sample_refuses_until_it_reads(
    world: World, capsys
) -> None:
    # The first run stored its record and lost its pin write, and the listing then failed.
    _paper_on_older(world)
    plant_sample(world.paper)
    world.samples_read = True
    world.pin_fails = True
    assert world.promote() == 1
    world.pin_fails = False
    read = world.paper
    _unlisted_samples(world)
    out = _output(world, capsys, 1)
    assert out == _kept(world, capsys) and _pin(world) == OLDER
    assert world.reports[-1] is Reason.CHECK_FAILED
    world.paper = read
    assert world.promote() == 0 and _pin(world) == DIGEST


def test_a_record_from_before_the_sample_never_hides_a_replay_owed(world: World, capsys) -> None:
    # Paper took DIGEST, went back to OLDER by hand, and a sample then opened on OLDER.
    _put(
        world.paper,
        promotion_record_key(DIGEST),
        json.dumps({"format": 1, "digest": DIGEST, "replay_owed": []}).encode(),
    )
    _paper_on_older(world)
    out = _output(world, capsys, 1)
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) == OLDER
    assert out == _kept(world, capsys)


def test_a_kept_record_that_owes_another_sample_never_hides_this_one_s_replay(
    world: World, capsys
) -> None:
    # The first run's pin write failed, its sample ended, and another opened on the same release.
    _paper_on_older(world)
    world.pin_fails = True
    assert world.promote() == 1
    world.samples = lambda: (dataclasses.replace(OPEN, registration="a-later-1"),)
    world.pin_fails = False
    out = _output(world, capsys, 1)
    assert out == _kept(world, capsys) and _pin(world) == OLDER
    assert world.reports[-1] is Reason.CHECK_FAILED


@pytest.mark.parametrize(
    "session",
    [
        {"end": Compared.DIFFERS},
        {"end": Compared.UNCOMPARED},
        {"replay_release": OLDER},
        {"replay_bytes": b"{}"},
        {"replay_sha": "0" * 64},
        {"replay_halted": True},
    ],
    ids=[
        "differs", "not-compared", "another-release", "unreadable", "other-bytes",
        "comparison-halted",
    ],
)  # fmt: skip
def test_a_comparison_that_does_not_match_holds_the_digest(world: World, capsys, session) -> None:
    _only_session(world, **session)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    # The hold pages nothing, because the comparison pages each difference and its own halt.
    assert world.reports == [None] and _pin(world) is None
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))
    out = capsys.readouterr().out
    assert "step 3 of 10 waits" in out and "nothing pages" in out


def test_a_decision_the_comparison_leaves_out_holds_the_digest(world: World, capsys) -> None:
    world.shadow = FolderStore(world.tmp / "short")
    write_session(world.shadow, earlier=(AT - timedelta(minutes=20),))
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    replay = ReplayResult(
        session=AT.date(), release=DIGEST, started_at=AT, ended_at=AT, seconds=1, replayed=1,
        decisions=(DecisionCompared(AT, Compared.MATCHED, "no difference"),),
    )  # fmt: skip
    file = encode_output(ReplayResult, OutputFile(_header(REPLAY_STAGE, AT), (replay,), False))
    key = output_key("shadow", RUN, AT, REPLAY_STAGE, REPLAY_OUTPUT)
    world.shadow = _Replacing(world.shadow, key, file)
    assert world.promote() == 0
    assert _pin(world) is None
    assert capsys.readouterr().out.endswith(
        "step 3 of 10 waits. It requires that no comparison shadow stored on the digest differs, "
        f"but shadow's session {RUN}'s comparison with a replay does not match on at least one "
        "decision, so the digest is held until a later one.\n"
        "Paper keeps its pin, and nothing pages.\n"
    )


class _Replacing:
    """Shadow's store answering one key with other bytes, and its comparison result to match."""

    def __init__(self, store: FolderStore, key: str, data: bytes) -> None:
        self.store, self.key, self.data = store, key, data
        self.result = result_key("shadow", RUN, AT, REPLAY_STAGE)

    def get(self, key: str) -> bytes:
        if key == self.key:
            return self.data
        if key == self.result:
            found = promotion.decode(self.store.get(key), DecisionResult)
            ref = BlobRef(self.key, sha256_of(self.data))
            return encode(DecisionResult(found.header, (ref,), found.halt))
        return self.store.get(key)

    def __getattr__(self, name: str):
        return getattr(self.store, name)


@pytest.mark.parametrize(
    "session",
    [
        {"no_decisions": True},
        {"halted": True},
        {"end": Compared.EXPLAINED},
    ],
    ids=["no-decisions", "decision-halted", "explained"],
)
def test_a_session_with_no_difference_stored_holds_nothing(world: World, session) -> None:
    _only_session(world, **session)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    assert _pin(world) == DIGEST and world.reports == [None]


def test_a_session_whose_comparison_was_never_stored_holds_the_digest(world: World, capsys) -> None:
    _hide(world, result_key("shadow", RUN, AT, REPLAY_STAGE))
    assert world.promote() == 0
    assert _pin(world) is None and world.reports == [None]
    assert "stored no comparison with a replay" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("first", "second"),
    [(Compared.MATCHED, Compared.DIFFERS), (Compared.DIFFERS, Compared.MATCHED)],
    ids=["later-differs", "earlier-differs"],
)
def test_a_difference_in_any_session_on_the_digest_holds_it(
    tmp_path: Path, first: Compared, second: Compared
) -> None:
    shadow = FolderStore(tmp_path / "two")
    write_deploy(shadow, at="2026-12-02T14:00:00Z")
    write_session(shadow, run="2026-12-02", at=AT - timedelta(days=1), end=first)
    write_session(shadow, end=second)
    with pytest.raises(promotion.NotYet, match="does not match on at least one decision"):
        promotion.differences(shadow, ["shadow"], DIGEST)
    matched = FolderStore(tmp_path / "matched")
    write_deploy(matched, at="2026-12-02T14:00:00Z")
    write_session(matched, run="2026-12-02", at=AT - timedelta(days=1))
    write_session(matched)
    promotion.differences(matched, ["shadow"], DIGEST)


@pytest.mark.parametrize("differs", [0, 1], ids=["first", "last"])
def test_a_difference_on_any_decision_of_a_session_holds_the_digest(
    tmp_path: Path, differs: int
) -> None:
    shadow, times = FolderStore(tmp_path / "decisions"), (AT - timedelta(minutes=20), AT)
    write_session(shadow, earlier=times[:1])
    write_deploy(shadow)
    ends = [Compared.DIFFERS if n == differs else Compared.MATCHED for n in range(2)]
    compared = tuple(
        DecisionCompared(at, end, "no difference") for at, end in zip(times, ends, strict=True)
    )
    replay = ReplayResult(
        session=AT.date(), release=DIGEST, started_at=AT, ended_at=AT, seconds=1, replayed=2,
        decisions=compared,
    )  # fmt: skip
    file = encode_output(ReplayResult, OutputFile(_header(REPLAY_STAGE, AT), (replay,), False))
    key = output_key("shadow", RUN, AT, REPLAY_STAGE, REPLAY_OUTPUT)
    with pytest.raises(promotion.NotYet, match="does not match on at least one decision"):
        promotion.differences(_Replacing(shadow, key, file), ["shadow"], DIGEST)


def test_a_difference_on_any_deployment_holds_the_digest(tmp_path: Path) -> None:
    shadow = FolderStore(tmp_path / "deployments")
    write_session(shadow, end=Compared.DIFFERS)
    write_deploy(shadow)
    with pytest.raises(promotion.NotYet, match="does not match"):
        promotion.differences(shadow, ["elsewhere", "shadow"], DIGEST)


def _pinned(digest: str) -> bytes:
    return json.dumps({"digest": digest}).encode()


def test_a_run_that_halted_holds_the_digest_where_its_comparison_differs(
    tmp_path: Path,
) -> None:
    shadow = FolderStore(tmp_path / "halted")
    write_deploy(shadow)
    earlier = AT - timedelta(hours=1)
    write_session(shadow, end=Compared.DIFFERS, halted_run=True, earlier=(earlier,))
    # After a run halt the supervisor writes a halt result at every decision with none, so
    # only the last decision's comparison result shows whether a comparison was stored.
    halt = HaltRecord(
        reason="the run halted", cause=None, restart_records=(), found_outputs=(), unstored=()
    )
    found = DecisionResult(header=_header(REPLAY_STAGE, earlier), outputs=(), halt=halt)
    _put(shadow, result_key("shadow", RUN, earlier, REPLAY_STAGE), encode(found))
    with pytest.raises(promotion.NotYet, match="does not match on at least one decision"):
        promotion.differences(shadow, ["shadow"], DIGEST)


@pytest.mark.parametrize(
    "session",
    [
        {},
        {"end": Compared.DIFFERS, "replay_halted": True},
        {"end": Compared.DIFFERS, "release": OLDER},
        {"end": Compared.DIFFERS, "no_replay": True},
    ],
    ids=["matched", "comparison-halted", "another-release", "no-comparison"],
)
def test_a_run_that_halted_with_no_difference_stored_holds_nothing(tmp_path: Path, session) -> None:
    shadow = FolderStore(tmp_path / "halted")
    write_deploy(shadow)
    write_session(shadow, halted_run=True, **session)
    promotion.differences(shadow, ["shadow"], DIGEST)


@pytest.mark.parametrize(
    "session",
    [
        {"plan_release": OLDER},
        {"release": OLDER, "plan_release": DIGEST, "end": Compared.DIFFERS},
        {"release": OLDER, "plan_release": "sha256:" + "e" * 64},
    ],
    ids=["plan-names-another-release", "stop-names-another-release", "two-other-releases"],
)
def test_a_plan_and_a_stop_that_disagree_on_the_digest_refuse(tmp_path: Path, session) -> None:
    shadow = FolderStore(tmp_path / "disagree")
    write_deploy(shadow)
    write_session(shadow, **session)
    with pytest.raises(Refused, match="plan names another release than its stop") as refused:
        promotion.differences(shadow, ["shadow"], DIGEST)
    assert refused.value.reason is Reason.CHECK_FAILED


def test_a_run_that_ended_with_no_record_holds_the_digest_where_its_comparison_differs(
    tmp_path: Path,
) -> None:
    shadow = FolderStore(tmp_path / "lost")
    write_deploy(shadow)
    write_session(shadow, end=Compared.DIFFERS, lost_run=True)
    with pytest.raises(promotion.NotYet, match="does not match on at least one decision"):
        promotion.differences(shadow, ["shadow"], DIGEST)


def test_a_run_with_no_stop_and_no_comparison_holds_nothing(tmp_path: Path) -> None:
    # A session still running, or one lost before its last decision, has stored no comparison.
    shadow = FolderStore(tmp_path / "running")
    write_deploy(shadow)
    write_session(shadow, end=Compared.DIFFERS, lost_run=True, no_replay=True)
    promotion.differences(shadow, ["shadow"], DIGEST)


def test_a_decision_the_comparison_lists_twice_must_match_both_times(tmp_path: Path) -> None:
    shadow = FolderStore(tmp_path / "twice")
    write_deploy(shadow)
    write_session(shadow)
    replay = ReplayResult(
        session=AT.date(), release=DIGEST, started_at=AT, ended_at=AT, seconds=1, replayed=1,
        decisions=(
            DecisionCompared(AT, Compared.DIFFERS, "a difference"),
            DecisionCompared(AT, Compared.MATCHED, "no difference"),
        ),
    )  # fmt: skip
    file = encode_output(ReplayResult, OutputFile(_header(REPLAY_STAGE, AT), (replay,), False))
    key = output_key("shadow", RUN, AT, REPLAY_STAGE, REPLAY_OUTPUT)
    with pytest.raises(promotion.NotYet, match="does not match on at least one decision"):
        promotion.differences(_Replacing(shadow, key, file), ["shadow"], DIGEST)


def test_a_comparison_naming_a_decision_the_plan_does_not_refuses(tmp_path: Path) -> None:
    shadow = FolderStore(tmp_path / "extra")
    write_deploy(shadow)
    write_session(shadow)
    replay = ReplayResult(
        session=AT.date(), release=DIGEST, started_at=AT, ended_at=AT, seconds=1, replayed=2,
        decisions=(
            DecisionCompared(AT - timedelta(minutes=20), Compared.DIFFERS, "a difference"),
            DecisionCompared(AT, Compared.MATCHED, "no difference"),
        ),
    )  # fmt: skip
    file = encode_output(ReplayResult, OutputFile(_header(REPLAY_STAGE, AT), (replay,), False))
    key = output_key("shadow", RUN, AT, REPLAY_STAGE, REPLAY_OUTPUT)
    with pytest.raises(Refused, match="names a decision its plan does not") as refused:
        promotion.differences(_Replacing(shadow, key, file), ["shadow"], DIGEST)
    assert refused.value.reason is Reason.CHECK_FAILED


@pytest.mark.parametrize(
    "ended", [{"lost_run": True}, {"halted_run": True}], ids=["lost", "halted"]
)
def test_a_run_that_stored_a_decision_and_no_plan_refuses(tmp_path: Path, ended) -> None:
    shadow = FolderStore(tmp_path / "planless")
    write_deploy(shadow)
    write_session(shadow, end=Compared.DIFFERS, no_plan=True, **ended)
    with pytest.raises(Refused, match="stored a decision and no plan") as refused:
        promotion.differences(shadow, ["shadow"], DIGEST)
    assert refused.value.reason is Reason.READ_FAILED


def test_a_run_that_ended_before_its_plan_holds_nothing(tmp_path: Path) -> None:
    # Nothing is stored under a decision time before the plan, so this folder holds no
    # decision. differences reads only the plan and the stop, so the bytes are never read.
    shadow = FolderStore(tmp_path / "early")
    write_deploy(shadow)
    for key in (
        run_halt_key("shadow", RUN),
        core_keys.supervisor_start_key("shadow", RUN, "boot", 1),
        core_keys.ping_entry_key("shadow", RUN, AT),
        core_keys.drill_faults_key("shadow", RUN),
        core_keys.run_cap_key("shadow", RUN, "execution"),
        core_keys.page_claim_key("shadow", RUN, "page"),
    ):
        _put(shadow, key, b"{}")
    promotion.differences(shadow, ["shadow"], DIGEST)


def test_a_session_on_other_releases_is_not_read(tmp_path: Path) -> None:
    shadow = FolderStore(tmp_path / "other")
    write_deploy(shadow)
    write_session(shadow, release=OLDER, end=Compared.DIFFERS)
    promotion.differences(shadow, ["shadow"], DIGEST)


def test_a_difference_holds_the_digest_however_old(tmp_path: Path) -> None:
    # The run is the day after the deploy, with matched sessions since, and the rule reads back
    # to the deploy however long ago.
    shadow = FolderStore(tmp_path / "old")
    write_deploy(shadow, at="2026-10-01T14:00:00Z")
    write_session(shadow, run="2026-10-02", at=datetime(2026, 10, 2, 20, 40, tzinfo=UTC),
                  end=Compared.DIFFERS)  # fmt: skip
    for day in (5, 6, 7):
        at = datetime(2026, 10, day, 20, 40, tzinfo=UTC)
        write_session(shadow, run=f"2026-10-0{day}", at=at)
    write_session(shadow)
    with pytest.raises(promotion.NotYet, match="session 2026-10-02's comparison"):
        promotion.differences(shadow, ["shadow"], DIGEST)


def test_a_run_before_the_digest_deployed_is_not_read(tmp_path: Path) -> None:
    shadow = FolderStore(tmp_path / "before")
    write_deploy(shadow, at="2026-12-03T14:00:00Z")
    write_session(shadow, run="2026-12-02", at=AT - timedelta(days=1), end=Compared.DIFFERS)
    write_session(shadow)
    promotion.differences(shadow, ["shadow"], DIGEST)


class _PinUnanswering(FolderStore):
    def get(self, key: str) -> bytes:
        if key == release_pin_key():
            raise StoreUnavailable(key, "no answer")
        return super().get(key)


@pytest.mark.parametrize(
    ("pin", "reason", "said"),
    [
        (None, Reason.CHECK_FAILED, "shadow holds no pin"),
        (b'{"digest": "latest"}', Reason.CHECK_FAILED, "shadow's pin names no digest"),
        (b'{"digest": null}', Reason.CHECK_FAILED, "shadow's pin names no digest"),
        (b"not json", Reason.CHECK_FAILED, "shadow's pin names no digest"),
        (b"[]", Reason.CHECK_FAILED, "shadow's pin names no digest"),
        (_pinned("x" + DIGEST), Reason.CHECK_FAILED, "shadow's pin names no digest"),
        (_pinned(DIGEST + "0"), Reason.CHECK_FAILED, "shadow's pin names no digest"),
        (_pinned(DIGEST.upper()), Reason.CHECK_FAILED, "shadow's pin names no digest"),
        (_pinned(DIGEST[:-1]), Reason.CHECK_FAILED, "shadow's pin names no digest"),
        ("unanswered", Reason.READ_FAILED, "shadow's pin could not be read: no answer"),
    ],
    ids=[
        "missing", "not-a-digest", "null", "not-json", "not-an-object", "padded-before",
        "padded-after", "upper-case", "short", "unanswered",
    ],
)  # fmt: skip
def test_a_shadow_pin_that_names_no_digest_refuses(
    world: World, capsys, pin, reason: Reason, said: str
) -> None:
    store = _PinUnanswering if pin == "unanswered" else FolderStore
    world.shadow = store(world.tmp / "pinned")
    write_session(world.shadow)
    write_deploy(world.shadow)
    if isinstance(pin, bytes):
        _put(world.shadow, release_pin_key(), pin)
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert said in out and f"step 1 of 10 refused, for {reason}" in out
    assert world.reports == [reason] and _pin(world) is None


def test_a_shadow_rolled_back_never_takes_paper_back(world: World, capsys) -> None:
    write_deploy(world.shadow, OLDER)
    _put(world.paper, release_pin_key(), json.dumps({"digest": DIGEST}).encode())
    write_shadow_pin(world.shadow, OLDER)
    assert world.promote() == 0
    assert world.pins == [] and _pin(world) == DIGEST and world.reports == [None]
    assert "shadow deployed after this one" in capsys.readouterr().out


def test_the_default_seam_asks_whether_paper_s_account_has_a_sample_open(
    world: World, monkeypatch
) -> None:
    asked = []

    def open_samples(store, account: str) -> tuple[OpenSample, ...]:
        asked.append((store, account))
        return ()

    monkeypatch.setattr(SCRIPT.sample, "open_samples", open_samples)
    job = SCRIPT.Promote(
        REPO, "9-1", world.shadow, world.paper, world.put_pin,
        world.reports.append, run=world.run, read_apply=world.read_apply, now=lambda: NOW,
        git=lambda args: world.git(args), start_vm=world.start_vm,
    )  # fmt: skip
    assert job() == 0
    # Step 9 asks once, just before it writes the record.
    assert asked == [(world.paper, "paper1")]
