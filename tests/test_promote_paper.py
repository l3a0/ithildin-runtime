"""Paper's promotion job, for #398: a promotion, each refusal, a re-run, and the job.

scripts/promote_paper.py runs only on promote.yml's schedule or the owner's dispatch on `main`,
with the promotion role, so no pull request runs it. These drive it over two folder stores
standing in for shadow's and paper's buckets, a stand-in for healthchecks.io's read-only API,
and one for gh, and write every record shadow's runtime writes with the runtime's own types and
encoder, so a renamed field fails here. One records every call a promotion makes to either
store, and holds each against the promotion role's policy file and shadow's bucket's grant, so a
step that starts a new read fails here rather than on paper's first night.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import re
import subprocess
import sys
import traceback
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    BOOK_DIFFERS,
    DRILL_RECORD_FORMAT,
    DRILLS,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    SAMPLE_FORMAT,
    BlobHeader,
    BlobMissing,
    BlobRef,
    DecisionResult,
    DrillRecord,
    ExchangeTime,
    Halt,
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
    build_plan,
    decode,
    deploy_record_key,
    drill_record_key,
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
from ithildinruntime.runtime.deployment import ENVIRONMENTS, stop_calendar, timer_calendar
from ithildinruntime.runtime.promotion import Check, Reason, Refused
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
CHECK = "ithildin-shadow-shadow"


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
    pings: tuple[datetime, ...] = (),
    no_decisions: bool = False,
    replay_sha: str | None = None,
    replay_halted: bool = False,
    halted_run: bool = False,
    lost_run: bool = False,
    no_replay: bool = False,
    no_plan: bool = False,
) -> None:
    """One finished shadow session, as shadow's runtime stores it.

    `halted_run` stores a run halt in place of the stop, as the supervisor does, and
    `lost_run` stores neither, as a machine lost mid-session leaves it. `no_replay`
    and `no_plan` leave the comparison's result, or the plan, unstored.

    Its last decision is at `at`, with a data result and the comparison. `earlier` adds
    decisions before it with no result of their own, and `pings` adds ping-only times.
    """
    decisions = () if no_decisions else (*earlier, at)
    plan = Plan(
        format=1, deployment="shadow", run=run, mode=Mode.SHADOW,
        release=plan_release or release,
        decisions=tuple(PlanDecision(t, ("chan_bollinger",)) for t in decisions), pings=pings,
    )  # fmt: skip
    if not no_plan:
        _put(shadow, plan_key("shadow", run), encode(plan))
    halt = HaltRecord(
        reason="a stage halted", cause=None, restart_records=(), found_outputs=(), unstored=()
    )
    data = DecisionResult(
        header=_header("data", at, run, release), outputs=(), halt=halt if halted else None
    )
    _put(shadow, result_key("shadow", run, at, "data"), encode(data))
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


class Checks:
    """healthchecks.io's read-only API for shadow's one check."""

    def __init__(self) -> None:
        self.last_ping: datetime | None = AT + timedelta(seconds=5)
        self.down: list[datetime] = []
        self.fails = False
        self.since: list[datetime] = []

    def find(self, name: str) -> Check:
        if self.fails:
            raise Refused(Reason.READ_FAILED, "healthchecks.io did not answer a read of the checks")
        assert name == CHECK
        return Check(name, "k" * 40, self.last_ping)

    def downs(self, check: Check, since: datetime) -> list[datetime]:
        self.since.append(since)
        return [d for d in self.down if d >= since]


def _done(code: int = 0, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, out, "")


class World:
    """Shadow's and paper's buckets, the dead-man check, gh and the job's own two seams."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.shadow = FolderStore(tmp / "shadow")
        self.paper = FolderStore(tmp / "paper")
        self.checks = Checks()
        self.attested = 0
        self.files = [{"filename": "src/ithildinruntime/core/keys.py"}]
        self.jobs: list[dict] | None = [
            {"name": "tofu apply (paper)", "status": "completed", "conclusion": "success"}
        ]
        self.reports: list[Reason | None] = []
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
        # Whether paper has a registered sample open, which keeps step 3's wait for health, and
        # the owner's reason, without which an open sample holds every release.
        self.sample = True
        self.reason = "a fix to the gate"
        self.samples_asked = 0
        # Whether the run reads paper's own records rather than `sample`.
        self.samples_read = False
        # What git lists of the commits since paper's release, and the ranges asked for.
        self.logged = ""
        self.ranges: list[str] = []
        write_session(self.shadow)
        write_deploy(self.shadow)
        write_shadow_pin(self.shadow)

    def git_or_log(self, args: list[str]) -> subprocess.CompletedProcess:
        if args[0] == "log":
            assert args[1:3] == ["--first-parent", "--format=%H %s"] and len(args) == 4
            self.ranges.append(args[3])
            return _done(out=self.logged)
        return self.git(args)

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

    def read_apply(self, repo: str, commit: str) -> list[dict] | None:
        if self.apply_error is not None:
            raise self.apply_error
        return self.jobs

    def job(self) -> ModuleType:
        return SCRIPT.Promote(
            REPO, "9-1", self.shadow, self.paper, self.checks, self.put_pin, self.reports.append,
            run=self.run, read_apply=self.read_apply, now=lambda: NOW,
            git=self.git_or_log, head=self.head, reason=self.reason,
            samples=None if self.samples_read else self.samples,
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


def test_a_healthy_digest_is_promoted_once(world: World, capsys) -> None:
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    # The record holds the counts, and the pin names the digest after it.
    assert record["digest"] == DIGEST and record["commit"] == COMMIT
    assert record["sessions"] == {"shadow": [RUN]} and record["decisions"] == {"shadow": 1}
    assert record["waited_for_shadow"] is True and record["drilled"] == {}
    assert _pin(world) == DIGEST and world.reports == [None]
    out = capsys.readouterr().out
    assert "10 of 10 steps passed" in out and "leave out" not in out
    # A second run changes nothing.
    assert world.promote() == 0
    assert world.pins == [DIGEST] and world.reports == [None, None]
    assert "Paper's pin already names the digest" in capsys.readouterr().out
    # The ping leg reads from the session's first expected ping.
    assert world.checks.since[0] == AT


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


def _checks_fail(world: World) -> None:
    world.checks.fails = True


REFUSALS = [
    (_block_shadow, Reason.BLOCKED, "ithildin-runtime-shadow's bucket"),
    (_block_paper, Reason.BLOCKED, "ithildin-runtime-paper's bucket"),
    (_pause, Reason.PAUSED, "a person paused promotion to paper"),
    (_no_deploy, Reason.CHECK_FAILED, "no deploy record"),
    (_unattested, Reason.CHECK_FAILED, "no attestation by"),
    (_apply_failed, Reason.CHECK_FAILED, "tofu apply (paper) job did not pass"),
    (_no_single_apply_run, Reason.CHECK_FAILED, "GitHub named no single infra.yml run"),
    (_apply_unreadable, Reason.READ_FAILED, "gh could not read infra.yml's runs"),
    (_commit_unread, Reason.READ_FAILED, "did not answer a read of the commit"),
    (_commit_not_json, Reason.READ_FAILED, "answered with what is not JSON"),
    (_no_plan, Reason.READ_FAILED, "has a stop record and no plan"),
    (_stop_gone, Reason.READ_FAILED, "stop record was listed and is gone"),
    (_checks_fail, Reason.READ_FAILED, "healthchecks.io did not answer"),
]


def _no_deploy_beside_shadow_s_pin(world: World) -> None:
    _no_deploy(world)
    write_shadow_pin(world.shadow)


@pytest.mark.parametrize(("breaks", "reason", "said"), REFUSALS)
def test_each_refusal_writes_nothing_and_reports_its_reason(
    world: World, capsys, breaks, reason: Reason, said: str
) -> None:
    _refuses(world, capsys, breaks, reason, said)


@pytest.mark.parametrize(
    ("breaks", "reason", "said"),
    [
        *[r for r in REFUSALS if r[0] not in (_no_deploy, _checks_fail)],
        (_no_deploy_beside_shadow_s_pin, Reason.CHECK_FAILED, "no deploy record"),
    ],
)
def test_each_refusal_with_no_sample_open_writes_nothing_and_reports_its_reason(
    world: World, capsys, breaks, reason: Reason, said: str
) -> None:
    # Every step but 1 and 3 refuses as it does while a sample is open.
    world.sample = False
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


def test_only_the_newest_finished_session_s_digest_is_judged(world: World) -> None:
    # Shadow moved on to OLDER, whose own session is not healthy. DIGEST, healthy on its session,
    # is never promoted in its place.
    write_session(
        world.shadow,
        run="2026-12-04",
        at=AT + timedelta(days=1),
        release=OLDER,
        end=Compared.DIFFERS,
    )
    write_shadow_pin(world.shadow, OLDER)
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None


def _only_session(world: World, **session) -> None:
    """Shadow holding one session, written with these changes, and its deploy record."""
    world.shadow = FolderStore(world.tmp / "only")
    write_session(world.shadow, **session)
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)


@pytest.mark.parametrize(
    "unhealthy",
    [
        lambda w: write_session(
            w.shadow, end=Compared.UNCOMPARED, run="2026-12-02", at=AT - timedelta(days=1)
        ),
        lambda w: write_session(
            w.shadow, end=Compared.DIFFERS, run="2026-12-02", at=AT - timedelta(days=1)
        ),
        lambda w: write_session(
            w.shadow, replay_release=OLDER, run="2026-12-02", at=AT - timedelta(days=1)
        ),
        lambda w: _put(
            w.shadow,
            run_halt_key("shadow", RUN),
            encode(RunHalt(format=1, deployment="shadow", run=RUN, reason="x", halted_at=AT)),
        ),
        lambda w: _only_session(w, plan_release=OLDER),
        lambda w: _only_session(w, no_decisions=True),
        lambda w: _only_session(w, replay_sha="e" * 64),
        lambda w: _only_session(w, replay_halted=True),
    ],
    ids=[
        "not-compared",
        "differs",
        "another-release",
        "run-halt",
        "plan-names-another",
        "no-decisions",
        "other-bytes",
        "comparison-halted",
    ],
)
def test_an_unhealthy_session_on_the_digest_keeps_it_waiting(
    world: World, unhealthy, capsys
) -> None:
    unhealthy(world)
    assert world.promote() == 0
    assert "waits" in capsys.readouterr().out
    assert world.reports == [None] and _pin(world) is None


THANKSGIVING = date(2026, 11, 26)
HALF_DAY = date(2026, 11, 27)
CHRISTMAS = date(2026, 12, 25)


def holiday_pings(day: date) -> tuple[datetime, ...]:
    """The ping-only entries shadow's own schedules give a weekday market holiday."""
    built = build_plan(
        deployment="shadow", mode=Mode.SHADOW, release=DIGEST,
        schedules=ENVIRONMENTS["shadow"].deployment.schedules, first=day, last=day,
    )  # fmt: skip
    assert built.plan.decisions == ()
    return built.plan.pings


def write_holiday(
    shadow: FolderStore,
    day: date,
    pings: tuple[datetime, ...] | None = None,
    *,
    plan_release: str = DIGEST,
    stop_release: str = DIGEST,
    halted: bool = False,
) -> tuple[datetime, ...]:
    """A run whose plan holds ping-only entries and no decision, and its stop.

    `pings` defaults to the day's entries as shadow's schedules give a holiday. With
    `plan_release` or `halted` it stores records the supervisor never writes together, a
    stop naming another release than its plan or a stop beside a run halt, to pin the guards.
    """
    run = day.isoformat()
    pings = holiday_pings(day) if pings is None else pings
    plan = Plan(
        format=1, deployment="shadow", run=run, mode=Mode.SHADOW, release=plan_release,
        decisions=(), pings=pings,
    )  # fmt: skip
    _put(shadow, plan_key("shadow", run), encode(plan))
    if halted:
        halt = RunHalt(format=1, deployment="shadow", run=run, reason="x", halted_at=pings[-1])
        _put(shadow, run_halt_key("shadow", run), encode(halt))
    stop = RunStop(
        format=1, deployment="shadow", run=run, release=stop_release,
        stopped_at=pings[-1] + timedelta(hours=1),
    )  # fmt: skip
    _put(shadow, run_stop_key("shadow", run), encode(stop))
    return pings


def _decides(day: date, close: time = time(21)) -> datetime:
    """A session's decision at close−20, in UTC, for a December or November close."""
    return datetime.combine(day, close, UTC) - timedelta(minutes=20)


def _healthy(shadow: FolderStore, checks: Checks, now: datetime) -> promotion.Health:
    return promotion.healthy(shadow, "shadow", ["shadow"], DIGEST, checks, now)


def test_a_holiday_s_run_before_the_session_lets_the_digest_promote(world: World) -> None:
    write_holiday(world.shadow, THANKSGIVING)
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == DIGEST
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["sessions"] == {"shadow": [RUN]} and record["decisions"] == {"shadow": 1}


@pytest.mark.parametrize("days", [3, 10, 12])
def test_a_holiday_s_run_between_sessions_neither_counts_nor_keeps_the_digest_waiting(
    tmp_path: Path, days: int
) -> None:
    # Healthy sessions on 24 and 28 December, and Christmas's run between them, judged the
    # given days after the job's usual time on the night of Christmas: 3 is the first night
    # both sessions are stored, and 12 the last on which 24 December is inside LOOK_BACK.
    shadow = FolderStore(tmp_path / "holiday")
    eve, monday = date(2026, 12, 24), date(2026, 12, 28)
    write_session(shadow, run=eve.isoformat(), at=_decides(eve, time(18)))
    write_holiday(shadow, CHRISTMAS)
    write_session(shadow, run=monday.isoformat(), at=_decides(monday))
    checks = Checks()
    checks.last_ping = _decides(monday) + timedelta(seconds=5)
    now = datetime(2026, 12, 26, 2, tzinfo=UTC) + timedelta(days=days)
    health = _healthy(shadow, checks, now)
    assert health.sessions == {"shadow": (eve.isoformat(), monday.isoformat())}
    assert health.decisions == {"shadow": 2}


def test_a_holiday_s_run_alone_is_no_session(tmp_path: Path) -> None:
    shadow = FolderStore(tmp_path / "holiday")
    write_holiday(shadow, THANKSGIVING)
    with pytest.raises(promotion.NotYet, match="has 0 finished sessions and 0 counted"):
        _healthy(shadow, Checks(), NOW)


def test_a_holiday_s_run_counts_toward_no_session_where_two_are_needed(
    tmp_path: Path, monkeypatch
) -> None:
    # Slice 1 needs one session, which the decision count alone would also hold to, so a
    # count of two shows the holiday's run is left out of the sessions.
    monkeypatch.setattr(promotion, "SESSIONS", 2)
    shadow = FolderStore(tmp_path / "holiday")
    write_holiday(shadow, THANKSGIVING)
    write_session(shadow)
    with pytest.raises(promotion.NotYet, match="has 1 finished sessions and 1 counted"):
        _healthy(shadow, Checks(), NOW)


def test_a_session_whose_every_decision_halted_still_counts_as_a_session(
    tmp_path: Path, monkeypatch
) -> None:
    # It counts no decision, and still counts as a session, unlike a holiday's run.
    monkeypatch.setattr(promotion, "SESSIONS", 2)
    shadow = FolderStore(tmp_path / "halted")
    write_session(shadow, run="2026-12-02", at=AT - timedelta(days=1), halted=True)
    write_session(shadow)
    health = _healthy(shadow, Checks(), NOW)
    assert health.sessions == {"shadow": ("2026-12-02", RUN)}
    assert health.decisions == {"shadow": 1}


# -- A session a drill halted, #440

DRILLED_AT = datetime(2026, 12, 3, 21, 15, 4, 250000, tzinfo=UTC)
DRILLED_KEY = drill_record_key("stored-halt", DRILLED_AT)
BY = "arn:aws:sts::111111111111:assumed-role/Owner/someone"
NOTE = "a note only the bucket holds"


def write_drill(
    shadow: FolderStore,
    drill: str = "stored-halt",
    at: datetime = DRILLED_AT,
    *,
    deployment: str = "shadow",
    session: str = RUN,
    digest: str = DIGEST,
    held: bool = True,
) -> str:
    """One drill's record, as `ithildin drill record` stores it, and its key."""
    record = DrillRecord(
        format=DRILL_RECORD_FORMAT, drill=drill, row=DRILLS[drill].row, gate=DRILLS[drill].gate,
        environment="shadow", deployment=deployment, session=session, digest=digest, at=at,
        held=held, push=True if DRILLS[drill].push else None, email=None, by=BY, note=NOTE,
    )  # fmt: skip
    key = drill_record_key(drill, at)
    _put(shadow, key, encode(record))
    return key


def _drilled_before(world: World) -> None:
    """A drilled session the day before the healthy one, on the same digest."""
    write_session(world.shadow, run="2026-12-02", at=AT - timedelta(days=1))
    write_drill(world.shadow, session="2026-12-02")


def test_a_drilled_session_alone_never_promotes_its_release(world: World, capsys) -> None:
    # Shadow decides every 20 minutes and the drill halts one decision, so the session's other
    # decisions all compare as matched and would promote the release by themselves.
    run = "2026-12-03"
    earlier = AT - timedelta(minutes=20)
    _only_session(world, earlier=(earlier,), halted=True)
    whole = DecisionResult(header=_header("data", earlier, run), outputs=(), halt=None)
    _put(world.shadow, result_key("shadow", run, earlier, "data"), encode(whole))
    assert _healthy(world.shadow, world.checks, NOW).decisions == {"shadow": 1}
    key = write_drill(world.shadow)
    assert world.promote() == 0
    out = capsys.readouterr().out
    assert "shadow has 0 finished sessions and 0 counted decisions" in out
    assert f"leaving out 1 session a drill halted: shadow's {run}, by {key}" in out
    assert BY not in out and NOTE not in out
    assert world.reports == [None] and _pin(world) is None


def test_a_drilled_session_is_left_out_beside_a_healthy_one_and_named_apart(
    world: World, capsys
) -> None:
    _drilled_before(world)
    assert world.promote() == 0
    out = capsys.readouterr().out
    left = f"1 session a drill halted: shadow's 2026-12-02, by {DRILLED_KEY}"
    assert f"pass: the counts leave out {left}\n" in out
    # The job's log is public, and `by` names the account.
    assert BY not in out and NOTE not in out and "arn:" not in out
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["sessions"] == {"shadow": [RUN]} and record["decisions"] == {"shadow": 1}
    assert record["drilled"] == {"shadow": {"2026-12-02": [DRILLED_KEY]}}
    assert _pin(world) == DIGEST


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("drill", sorted(name for name, d in DRILLS.items() if d.halts))
def test_each_drill_that_halts_takes_its_session_out_whether_it_held_or_failed(
    tmp_path: Path, drill: str, held: bool
) -> None:
    shadow = FolderStore(tmp_path / "drilled")
    write_session(shadow)
    write_drill(shadow, drill, held=held)
    with pytest.raises(promotion.NotYet, match="has 0 finished sessions"):
        _healthy(shadow, Checks(), NOW)


@pytest.mark.parametrize(
    "record",
    [
        {"drill": "kill-switch"},
        {"digest": OLDER},
        {"session": "2026-12-02"},
        {"deployment": "shadow2"},
    ],
    ids=["halts-nothing", "another-digest", "another-session", "another-deployment"],
)
def test_a_drill_record_of_anything_else_leaves_the_session_counted(
    tmp_path: Path, record: dict
) -> None:
    shadow = FolderStore(tmp_path / "counted")
    write_session(shadow)
    write_drill(shadow, **record)
    health = _healthy(shadow, Checks(), NOW)
    assert health.sessions == {"shadow": (RUN,)} and health.drilled == {}


def test_a_holiday_s_run_a_drill_names_is_still_no_session(tmp_path: Path) -> None:
    # The run was never a session, so it is not one the drill took out of the counts either.
    shadow = FolderStore(tmp_path / "holiday")
    write_holiday(shadow, THANKSGIVING)
    write_session(shadow)
    write_drill(shadow, session=THANKSGIVING.isoformat())
    health = _healthy(shadow, Checks(), NOW)
    assert health.sessions == {"shadow": (RUN,)} and health.drilled == {}


def test_a_session_two_drills_name_lists_both_records(tmp_path: Path) -> None:
    shadow = FolderStore(tmp_path / "twice")
    write_session(shadow, run="2026-12-02", at=AT - timedelta(days=1))
    write_session(shadow)
    clock = write_drill(shadow, "clock", session="2026-12-02")
    halt = write_drill(shadow, session="2026-12-02")
    health = _healthy(shadow, Checks(), NOW)
    assert health.drilled == {"shadow": {"2026-12-02": (clock, halt)}}
    assert promotion.left_out_words(health.drilled) == (
        f"1 session a drill halted: shadow's 2026-12-02, by {clock} and {halt}"
    )


@pytest.mark.parametrize(
    "unhealthy",
    [{"end": Compared.DIFFERS}, {"replay_release": OLDER}, {"plan_release": OLDER}],
    ids=["differs", "another-release", "plan-names-another"],
)
def test_a_drill_s_record_never_excuses_an_unhealthy_session(
    tmp_path: Path, unhealthy: dict
) -> None:
    # A record only takes evidence away, so the drilled session's own fault still keeps the
    # digest waiting beside a healthy session.
    shadow = FolderStore(tmp_path / "unhealthy")
    write_session(shadow, run="2026-12-02", at=AT - timedelta(days=1), **unhealthy)
    write_session(shadow)
    with pytest.raises(promotion.NotYet) as before:
        _healthy(shadow, Checks(), NOW)
    write_drill(shadow, session="2026-12-02")
    with pytest.raises(promotion.NotYet) as after:
        _healthy(shadow, Checks(), NOW)
    assert after.value.why == before.value.why


def test_a_drill_s_record_never_excuses_a_missed_ping(world: World) -> None:
    _drilled_before(world)
    world.checks.down.append(AT - timedelta(days=1) + timedelta(seconds=1))
    assert world.promote() == 0
    assert _pin(world) is None


def _unreadable_record(world: World) -> None:
    _put(world.shadow, DRILLED_KEY, json.dumps({"by": BY, "note": NOTE}).encode())


def _record_quoted_by_the_codec(world: World) -> None:
    # Every field is there, so the codec's own words would quote the value of `at`.
    write_drill(world.shadow)
    body = json.loads(world.shadow.get(DRILLED_KEY))
    (world.tmp / "shadow" / DRILLED_KEY).write_text(json.dumps({**body, "at": BY}))


def _record_of_a_later_format(world: World) -> None:
    write_drill(world.shadow)
    record = decode(world.shadow.get(DRILLED_KEY), DrillRecord)
    later = encode(replace(record, format=DRILL_RECORD_FORMAT + 1))
    (world.tmp / "shadow" / DRILLED_KEY).write_bytes(later)


def _named_with_a_newline(world: World) -> None:
    _put(world.shadow, f"drills/stored-halt/20261203-{NOTE}\n::warning::x.json", b"{}")


def _named_with_an_arn(world: World) -> None:
    # A valid record beside it does not excuse the odd name.
    write_drill(world.shadow)
    _put(world.shadow, f"drills/stored-halt/20261203-{BY}.json", b"{}")


def _record_unanswered(world: World) -> None:
    write_drill(world.shadow)
    world.shadow = Failing(world.tmp / "shadow", gets=("drills/",))


def _record_gone(world: World) -> None:
    _hide(world, DRILLED_KEY)
    write_drill(world.shadow)


def _records_unlisted(world: World) -> None:
    world.shadow = Failing(world.tmp / "shadow", lists=("drills/stored-halt/",))


@pytest.mark.parametrize(
    ("breaks", "said"),
    [
        (_unreadable_record, f"the drill record at {DRILLED_KEY} is not one this checkout reads"),
        (_record_quoted_by_the_codec, f"at {DRILLED_KEY} is not one this checkout reads"),
        (_record_of_a_later_format, f"at {DRILLED_KEY} is not one this checkout reads"),
        (_named_with_a_newline, "shadow's stored-halt drill records hold a name no drill record"),
        (_named_with_an_arn, "shadow's stored-halt drill records hold a name no drill record"),
        (_record_unanswered, f"the drill record at {DRILLED_KEY} could not be read"),
        (_record_gone, f"the drill record at {DRILLED_KEY} was listed and is gone"),
        (_records_unlisted, "shadow's stored-halt drill records could not be listed"),
    ],
    ids=[
        "not-a-record",
        "codec-words",
        "later-format",
        "newline-name",
        "arn-name",
        "no-answer",
        "gone",
        "not-listed",
    ],
)
def test_a_drill_record_the_job_cannot_read_refuses(
    world: World, capsys, breaks, said: str
) -> None:
    breaks(world)
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert said in out and f"refused, for {Reason.READ_FAILED}" in out
    assert BY not in out and NOTE not in out and "::warning::x" not in out
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def test_the_words_name_every_drilled_session() -> None:
    drilled = {"shadow": {"2026-12-03": ("c",), "2026-12-02": ("a", "b")}}
    assert promotion.left_out_words(drilled) == (
        "2 sessions a drill halted: shadow's 2026-12-02, by a and b, shadow's 2026-12-03, by c"
    )


def test_the_drill_records_are_read_from_the_first_day_the_sessions_are(tmp_path: Path) -> None:
    # The oldest session `healthy` reads is LOOK_BACK before now, and a record is written on or
    # after its session's date, so the listing starts on that day and reads nothing older.
    shadow = FolderStore(tmp_path / "window")
    first = (NOW - promotion.LOOK_BACK).date()
    start = datetime.combine(first, time(), UTC)
    kept = write_drill(shadow, at=start, session=first.isoformat())
    old = drill_record_key("stored-halt", start - timedelta(microseconds=1))
    _put(shadow, old, b"not json")
    assert promotion.drilled(shadow, DIGEST, NOW) == {("shadow", first.isoformat()): (kept,)}


def test_an_early_close_s_run_with_no_decision_is_no_session(tmp_path: Path) -> None:
    # An early close whose decisions all fell at or after its close pings through the full day.
    shadow = FolderStore(tmp_path / "half")
    afternoon = tuple(at + timedelta(days=1) for at in holiday_pings(THANKSGIVING)[9:])
    write_holiday(shadow, HALF_DAY, afternoon)
    write_session(shadow)
    assert _healthy(shadow, Checks(), NOW).sessions == {"shadow": (RUN,)}


@pytest.mark.parametrize("day", [date(2026, 11, 25), date(2026, 11, 30)])
def test_a_run_with_no_decision_on_a_full_trading_day_keeps_the_digest_waiting(
    tmp_path: Path, day: date
) -> None:
    # A release that dropped a trading day's decisions is what shadow exists to catch, so its
    # run never reads as a holiday's. Each day sits beside a holiday, a half day or a weekend,
    # so a check that read the next or the day before would pass it.
    shadow = FolderStore(tmp_path / "open")
    pings = tuple(at + (day - THANKSGIVING) for at in holiday_pings(THANKSGIVING))
    write_holiday(shadow, day, pings)
    write_session(shadow)
    with pytest.raises(promotion.NotYet, match=f"{day}'s plan holds no decision, on a full"):
        _healthy(shadow, Checks(), NOW)


def test_a_session_table_the_job_cannot_read_refuses_rather_than_reading_as_a_holiday(
    world: World, monkeypatch
) -> None:
    def unreadable():
        raise Halt("the session table's bytes do not match its SHA-256")

    monkeypatch.setattr(promotion, "load_sessions", unreadable)
    write_holiday(world.shadow, THANKSGIVING)
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None


@pytest.mark.parametrize(
    ("day", "session"),
    [(date(2028, 1, 4), date(2028, 1, 5)), (date(1992, 12, 30), date(1993, 1, 4))],
    ids=["after", "before"],
)
def test_a_run_with_no_decision_outside_the_session_table_keeps_the_digest_waiting(
    tmp_path: Path, day: date, session: date
) -> None:
    shadow = FolderStore(tmp_path / "outside")
    write_holiday(shadow, day, (datetime.combine(day, time(15), UTC),))
    write_session(shadow, run=session.isoformat(), at=_decides(session))
    checks = Checks()
    checks.last_ping = _decides(session) + timedelta(seconds=5)
    now = datetime.combine(session + timedelta(days=1), time(2), UTC)
    with pytest.raises(promotion.NotYet, match="on a day the session table does not cover"):
        _healthy(shadow, checks, now)


def test_a_plan_with_neither_a_decision_nor_a_ping_waits_beside_a_healthy_session(
    tmp_path: Path,
) -> None:
    shadow = FolderStore(tmp_path / "neither")
    write_session(shadow, run="2026-12-02", at=AT - timedelta(days=1), no_decisions=True)
    write_session(shadow)
    with pytest.raises(promotion.NotYet, match="2026-12-02's plan holds no decision$"):
        _healthy(shadow, Checks(), NOW)


# Each case writes a holiday's run and a healthy session on the digest, sets the dead-man
# check, and gives the start of the wait line. Thanksgiving's run comes before the half
# day's session where its check reads from its own first ping, so the session's own check
# from 17:40 on 27 November sees nothing, and after the 25 November session where its
# check reads its own last ping, which the session's check also passes.
def _holiday_down(shadow: FolderStore, checks: Checks) -> str:
    pings = write_holiday(shadow, THANKSGIVING)
    write_session(shadow, run=HALF_DAY.isoformat(), at=_decides(HALF_DAY, time(18)))
    checks.down.append(pings[0] + timedelta(minutes=30))
    checks.last_ping = _decides(HALF_DAY, time(18)) + timedelta(seconds=5)
    return "session 2026-11-26's dead-man check went down"


def _holiday_late(shadow: FolderStore, checks: Checks) -> str:
    write_session(shadow, run="2026-11-25", at=_decides(date(2026, 11, 25)))
    pings = write_holiday(shadow, THANKSGIVING)
    checks.last_ping = pings[-1] - timedelta(seconds=1)
    return "session 2026-11-26's dead-man check has no ping at or after"


def _holiday_halted(shadow: FolderStore, checks: Checks) -> str:
    write_holiday(shadow, THANKSGIVING, halted=True)
    write_session(shadow, run=HALF_DAY.isoformat(), at=_decides(HALF_DAY, time(18)))
    checks.last_ping = _decides(HALF_DAY, time(18)) + timedelta(seconds=5)
    return "session 2026-11-26 halted its run"


def _holiday_other_plan(shadow: FolderStore, checks: Checks) -> str:
    write_holiday(shadow, THANKSGIVING, plan_release=OLDER)
    write_session(shadow, run=HALF_DAY.isoformat(), at=_decides(HALF_DAY, time(18)))
    checks.last_ping = _decides(HALF_DAY, time(18)) + timedelta(seconds=5)
    return "session 2026-11-26's plan names another release than its stop"


@pytest.mark.parametrize(
    "holiday",
    [_holiday_down, _holiday_late, _holiday_halted, _holiday_other_plan],
    ids=["ping-down", "ping-missed", "run-halt", "plan-names-another"],
)
def test_an_unhealthy_holiday_s_run_keeps_the_digest_waiting(tmp_path: Path, holiday) -> None:
    shadow = FolderStore(tmp_path / "holiday")
    checks = Checks()
    said = holiday(shadow, checks)
    with pytest.raises(promotion.NotYet, match=re.escape(said)):
        _healthy(shadow, checks, datetime(2026, 11, 28, 2, tzinfo=UTC))


def test_a_halted_comparison_reads_as_no_comparison(world: World, capsys) -> None:
    # The comparison's own result holds the halt, so the session stored no replay to compare.
    _only_session(world, replay_halted=True)
    assert world.promote() == 0
    assert "stored no comparison with a replay" in capsys.readouterr().out
    assert world.reports == [None] and _pin(world) is None


def test_an_unreadable_comparison_keeps_the_digest_waiting(world: World, capsys) -> None:
    world.shadow = FolderStore(world.tmp / "unreadable")
    write_session(world.shadow, replay_bytes=b"{}")
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None
    assert "comparison is not one this checkout reads" in capsys.readouterr().out


def test_a_halted_decision_counts_toward_no_decision(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.shadow = FolderStore(tmp_path / "halted")
    write_session(world.shadow, halted=True)
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    assert _pin(world) is None


@pytest.mark.parametrize(
    "ping",
    [
        lambda c: c.down.append(AT + timedelta(minutes=1)),
        lambda c: setattr(c, "last_ping", AT - timedelta(seconds=1)),
        lambda c: setattr(c, "last_ping", None),
    ],
    ids=["down", "last-ping-before", "never-pinged"],
)
def test_the_ping_leg_keeps_the_digest_waiting(world: World, ping) -> None:
    ping(world.checks)
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None


def test_an_apply_still_running_waits(world: World) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.jobs = [{"name": "tofu apply (paper)", "status": "in_progress", "conclusion": None}]
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None


def test_no_finished_session_waits(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.shadow = FolderStore(tmp_path / "empty")
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0 and world.reports == [None]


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


class Answers:
    """healthchecks.io's two read-only answers, by URL."""

    def __init__(self, checks: object, flips: object) -> None:
        self.checks, self.flips = checks, flips
        self.urls: list[str] = []
        self.last = ""

    def __call__(self, url: str, key: str) -> bytes:
        assert key == "read-only"
        self.urls.append(url)
        found = self.flips if "/flips/" in url else self.checks
        self.last = str(found) if isinstance(found, Exception) else repr(found)
        if isinstance(found, Exception):
            raise found
        # Bytes go out as they are, for an answer that is not JSON.
        return found if isinstance(found, bytes) else json.dumps(found).encode()


# A key planted where a refusal could quote healthchecks.io's answer.
LEAK = "hc-read-123456789012"


def _check(name: str = CHECK, last: str | None = "2026-12-03T20:40:05+00:00") -> dict:
    # `desc` is the check's free text, so it carries the planted key too.
    return {
        "name": name,
        "unique_key": "a1b2c3",
        "status": "up",
        "last_ping": last,
        "n_pings": 9,
        "desc": LEAK,
    }


def _flips(*flips: dict) -> dict:
    """healthchecks.io's answer of a check's status changes: an object whose `flips` is the list.

    Its code returns `JsonResponse({"flips": [...]})` from `hc/api/views.py`'s `flips`, and its
    own `hc/api/tests/test_get_flips.py` pins `{"flips": []}`. Its API docs' example shows a bare
    list, which the server never sends, and every promotion refused reading for one (#539).
    """
    return {"flips": list(flips)}


def test_healthchecks_reads_one_check_by_name_and_its_downs() -> None:
    answers = Answers(
        {"checks": [_check(), _check("ithildin-paper-paper")]},
        _flips(
            {"timestamp": "2026-12-03T20:41:00+00:00", "up": 0},
            {"timestamp": "2026-12-03T20:50:00+00:00", "up": 1},
        ),
    )
    api = SCRIPT.Healthchecks("read-only", answers)
    check = api.find(CHECK)
    assert check == Check(CHECK, "a1b2c3", datetime(2026, 12, 3, 20, 40, 5, tzinfo=UTC))
    assert api.downs(check, AT) == [datetime(2026, 12, 3, 20, 41, tzinfo=UTC)]
    assert (
        answers.urls[1]
        == f"{SCRIPT.HEALTHCHECKS}/checks/a1b2c3/flips/?start={int(AT.timestamp()) - 1}"
    )


def _planted(**flip: object) -> dict:
    """A status change carrying the planted key in a field the reader does not read."""
    return {**flip, "planted": LEAK}


def _read_write_check() -> dict:
    """A check as healthchecks.io lists it under a key that is not read-only.

    Its `Check.to_dict` gives `unique_key` only under a read-only key, and `uuid` and
    `ping_url` otherwise.
    """
    check = {k: v for k, v in _check().items() if k != "unique_key"}
    return {**check, "uuid": LEAK, "ping_url": LEAK}


# Each refusal's whole line, as scripts/promote_paper.py writes it and the read-failed row of
# docs/what-a-person-runs.md describes it. A test compares the whole line, so a line that
# quotes anything of healthchecks.io's answer fails.
NO_LIST = f"healthchecks.io's answer of {CHECK}'s status changes holds no list"
UNREAD = f"a status change of {CHECK} cannot be read"
NO_CHECKS = "healthchecks.io's list of checks holds no checks"
NO_KEY = f"healthchecks.io gave {CHECK} no unique key"
NO_CHECKS_READ = "healthchecks.io did not answer a read of the checks"
NO_FLIPS_READ = f"healthchecks.io did not answer a read of {CHECK}'s status changes"


def _named(count: int) -> str:
    return f"healthchecks.io holds {count} checks named {CHECK}, not one"


@pytest.mark.parametrize(
    ("answers", "said"),
    [
        (Answers({"checks": [_check("ithildin-paper-paper")]}, _flips()), _named(0)),
        (Answers({"checks": [_check(), _check()]}, _flips()), _named(2)),
        # A check that is not an object reads as no check of that name.
        (Answers({"checks": [LEAK]}, _flips()), _named(0)),
        (Answers([_check()], _flips()), NO_CHECKS),
        (Answers({"error": LEAK}, _flips()), NO_CHECKS),
        (Answers({"checks": {"name": CHECK, "desc": LEAK}}, _flips()), NO_CHECKS),
        (
            Answers(OSError(f"no answer for {LEAK}"), _flips()),
            NO_CHECKS_READ,
        ),
        (Answers(b"<html>" + LEAK.encode(), _flips()), NO_CHECKS_READ),
        (
            Answers({"checks": [_check(last=LEAK)]}, _flips()),
            f"healthchecks.io gave {CHECK} a last ping it cannot read",
        ),
        (
            Answers({"checks": [{**_check(), "unique_key": "../" + LEAK}]}, _flips()),
            NO_KEY,
        ),
        # A key that is not read-only lists a check with no unique key and with its ping address.
        (Answers({"checks": [_read_write_check()]}, _flips()), NO_KEY),
        (Answers({"checks": [{**_check(), "unique_key": ""}]}, _flips()), NO_KEY),
        (
            Answers({"checks": [{**_check(), "last_ping": 0}]}, _flips()),
            f"healthchecks.io gave {CHECK} a last ping it cannot read",
        ),
        (Answers({"checks": [_check()]}, _flips(_planted(timestamp="x", up=0))), UNREAD),
        (Answers({"checks": [_check()]}, _flips({"timestamp": LEAK, "up": 0})), UNREAD),
        (
            Answers(
                {"checks": [_check()]}, _flips(_planted(timestamp="2026-12-03T20:41:00", up=0))
            ),
            UNREAD,
        ),
        (Answers({"checks": [_check()]}, _flips(_planted(timestamp=AT.isoformat(), up=2))), UNREAD),
        (Answers({"checks": [_check()]}, _flips(LEAK)), UNREAD),
        # A change with a time and no direction, or a null one, is no reading of up or down.
        (Answers({"checks": [_check()]}, _flips(_planted(timestamp=AT.isoformat()))), UNREAD),
        (
            Answers({"checks": [_check()]}, _flips(_planted(timestamp=AT.isoformat(), up=None))),
            UNREAD,
        ),
        (Answers({"checks": [_check()]}, [_planted(timestamp=AT.isoformat(), up=0)]), NO_LIST),
        (Answers({"checks": [_check()]}, {"error": LEAK}), NO_LIST),
        (Answers({"checks": [_check()]}, {"flips": None, "error": LEAK}), NO_LIST),
        (Answers({"checks": [_check()]}, {"flips": {}, "error": LEAK}), NO_LIST),
        (
            Answers({"checks": [_check()]}, {"flips": _planted(timestamp=AT.isoformat(), up=0)}),
            NO_LIST,
        ),
        (Answers({"checks": [_check()]}, {"flips": LEAK}), NO_LIST),
        (Answers({"checks": [_check()]}, LEAK), NO_LIST),
        (
            Answers({"checks": [_check()]}, OSError(f"401 for key {LEAK}")),
            NO_FLIPS_READ,
        ),
    ],
    ids=[
        "none",
        "two",
        "check-not-object",
        "checks-bare-list",
        "no-checks",
        "checks-not-list",
        "no-answer",
        "not-json",
        "bad-last-ping",
        "path",
        "no-unique-key",
        "empty-unique-key",
        "last-ping-not-text",
        "bad-flip",
        "flip-leak",
        "flip-without-zone",
        "bad-up",
        "flip-not-object",
        "flip-without-up",
        "flip-null-up",
        "bare-list",
        "no-flips",
        "null-flips",
        "empty-object-flips",
        "flips-not-list",
        "flips-leak",
        "not-an-object",
        "leak",
    ],
)
def test_a_read_of_healthchecks_that_fails_refuses(answers: Answers, said: str) -> None:
    api = SCRIPT.Healthchecks("read-only", answers)
    with pytest.raises(Refused) as refused:
        api.downs(api.find(CHECK), AT)
    assert refused.value.reason is Reason.READ_FAILED
    assert refused.value.why == said
    # A refusal names the read, never healthchecks.io's own words or the key. Every case plants
    # the key in the answer the refusal reads, so a line that quotes that answer fails here.
    assert LEAK in answers.last
    assert LEAK not in str(refused.value) and "read-only" not in str(refused.value)
    # Nor does a printed traceback of it show the failed read's own error. Python's two lines
    # that join a chained error both say "above exception".
    printed = "".join(traceback.format_exception(refused.value))
    assert LEAK not in printed and "above exception" not in printed
    assert "../" not in answers.urls[-1]


@pytest.mark.parametrize(
    ("answers", "said"),
    [
        (Answers({}, _flips()), NO_CHECKS),
        # A project whose checks were all deleted.
        (Answers({"checks": []}, _flips()), _named(0)),
        (Answers(None, _flips()), NO_CHECKS),
        (Answers({"checks": [_check()]}, {}), NO_LIST),
        (Answers({"checks": [_check()]}, []), NO_LIST),
        (Answers({"checks": [_check()]}, None), NO_LIST),
        (Answers({"checks": [_check()]}, _flips({})), UNREAD),
    ],
    ids=[
        "empty-checks",
        "empty-checks-list",
        "null-checks",
        "empty-flips",
        "empty-bare-list",
        "null-flips-answer",
        "empty-flip",
    ],
)
def test_an_empty_answer_from_healthchecks_refuses(answers: Answers, said: str) -> None:
    # An empty answer holds nothing to quote, so it sits apart from the planted-key cases, and
    # still refuses rather than reading as no checks or no status changes.
    api = SCRIPT.Healthchecks("read-only", answers)
    with pytest.raises(Refused) as refused:
        api.downs(api.find(CHECK), AT)
    assert refused.value.reason is Reason.READ_FAILED
    assert refused.value.why == said


def test_no_status_change_reads_as_no_down() -> None:
    # healthchecks.io answers `{"flips": []}` for a night with no change, as its own tests pin.
    api = SCRIPT.Healthchecks("read-only", Answers({"checks": [_check()]}, _flips()))
    assert api.downs(api.find(CHECK), AT) == []


def test_the_job_promotes_through_healthchecks_io_s_own_answers(world: World) -> None:
    # The job's own reader, fed the shape healthchecks.io sends, in place of the stand-in.
    world.checks = SCRIPT.Healthchecks("read-only", Answers({"checks": [_check()]}, _flips()))
    assert world.promote() == 0 and _pin(world) == DIGEST


def test_the_job_refuses_an_answer_healthchecks_io_never_sends(world: World) -> None:
    # The docs' bare list, through the job's own reader, writes nothing and reports read-failed.
    world.checks = SCRIPT.Healthchecks("read-only", Answers({"checks": [_check()]}, []))
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def test_the_job_waits_on_a_down_healthchecks_io_reports(world: World, capsys) -> None:
    down = _flips({"timestamp": "2026-12-03T20:41:00+00:00", "up": 0})
    world.checks = SCRIPT.Healthchecks("read-only", Answers({"checks": [_check()]}, down))
    assert world.promote() == 0
    assert "dead-man check went down at 2026-12-03T20:41:00+00:00" in capsys.readouterr().out
    assert world.reports == [None] and _pin(world) is None


def test_a_down_at_the_session_s_first_expected_time_counts() -> None:
    answers = Answers({"checks": [_check()]}, _flips({"timestamp": AT.isoformat(), "up": 0}))
    api = SCRIPT.Healthchecks("read-only", answers)
    assert api.downs(api.find(CHECK), AT) == [AT]
    assert api.downs(api.find(CHECK), AT + timedelta(seconds=1)) == []


def test_the_job_names_the_role_s_keys() -> None:
    # The bootstrap's policy grants these, and infra/modules/bootstrap's tests pin it.
    assert promotion_record_key(DIGEST) == f"release/promotions/{DIGEST}.json"
    assert promotion.check_name("shadow", "shadow") == CHECK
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


def test_the_workflow_runs_the_script_on_its_schedule_and_a_dispatch_that_takes_a_reason() -> None:
    loaded = _promote_job()
    # PyYAML reads the key `on` as True.
    assert set(loaded[True]) == {"schedule", "workflow_dispatch"}
    (name,) = loaded[True]["workflow_dispatch"]["inputs"]
    asked = loaded[True]["workflow_dispatch"]["inputs"][name]
    assert name == "reason" and asked["required"] is False and asked["default"] == ""
    (job,) = loaded["jobs"].values()
    # The reason reaches the script as data, through one variable, and no shell line holds it.
    passed = [step["env"]["REASON"] for step in job["steps"] if "REASON" in step.get("env", {})]
    assert passed == ["${{ inputs.reason }}"]
    text = (ROOT / ".github/workflows/promote.yml").read_text(encoding="utf-8")
    assert text.count("${{ inputs.") == 1 and "github.event.inputs" not in text
    assert not any("${{" in step.get("run", "") for step in job["steps"])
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
    [None, _halt, _pause, _block_paper, _drilled_before],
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
    assert ("s3:GetObject", release_pin_key()) in calls["shadow"]
    assert ("s3:GetObject", sample_opened_key("paper1", "chan-1")) in calls["paper"]
    assert (("s3:GetObject", sample_ended_key("paper1", "chan-1")) in calls["paper"]) is not sample
    if setup is _drilled_before:
        assert (("s3:GetObject", DRILLED_KEY) in calls["shadow"]) is sample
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


class Failing(FolderStore):
    """A folder store whose reads and listings under the given prefixes fail as S3 can."""

    def __init__(self, root: Path, gets: tuple[str, ...] = (), lists: tuple[str, ...] = ()):
        super().__init__(root)
        self.gets, self.lists = gets, lists

    def get(self, key: str) -> bytes:
        if key.startswith(self.gets):
            raise StoreUnavailable(key, "503 SlowDown")
        return super().get(key)

    def head(self, key: str):
        if key.startswith(self.gets):
            raise StoreUnavailable(key, "503 SlowDown")
        return super().head(key)

    def list(self, prefix: str, after: str | None = None):
        if prefix.startswith(self.lists):
            raise StoreUnavailable(prefix, "503 SlowDown")
        return super().list(prefix, after)


def test_a_run_halt_that_cannot_be_read_refuses_rather_than_reading_as_none(
    world: World, capsys
) -> None:
    world.shadow = Failing(world.tmp / "shadow", (f"runs/shadow/{RUN}/halt.json",))
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert "run halt could not be read" in out and f"refused, for {Reason.READ_FAILED}" in out
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def test_the_ping_leg_reads_from_the_session_s_first_expected_time(world: World) -> None:
    world.shadow = FolderStore(world.tmp / "pings")
    write_session(world.shadow, pings=(AT - timedelta(hours=1),))
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    world.checks.down.append(AT - timedelta(minutes=30))
    assert world.promote() == 0
    assert world.checks.since == [AT - timedelta(hours=1)] and _pin(world) is None


def test_a_last_ping_at_the_session_s_last_expected_time_counts(world: World) -> None:
    world.checks.last_ping = AT
    assert world.promote() == 0 and _pin(world) == DIGEST


def test_a_decision_with_no_result_of_its_own_counts_toward_none(world: World) -> None:
    world.shadow = FolderStore(world.tmp / "two")
    write_session(world.shadow, earlier=(AT - timedelta(hours=1),))
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["decisions"] == {"shadow": 1}


def test_a_fault_of_the_job_s_own_writes_nothing_after_it(world: World, monkeypatch) -> None:
    job = world.job()
    monkeypatch.setattr(job, "healthy", lambda: 1 / 0)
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
    # Shadow went back to OLDER and ran a healthy session on it, inside the run's window.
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
    # never held, and ran a healthy session on it.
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
    write_shadow_pin(world.shadow)
    for digest in (OLDER, DIGEST):
        if digest != bad:
            write_deploy(world.shadow, digest)
    body = {"format": 1, "digest": bad, "commit": COMMIT, "at": "2026-12-01T20:00:00Z"}
    data = b"not json" if deploy is None else json.dumps({**body, **deploy}).encode()
    _put(world.shadow, deploy_record_key(bad), data)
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
    write_shadow_pin(world.shadow)
    body = {"format": 1, "digest": DIGEST, "commit": COMMIT, "at": "2026-12-03T14:00:00Z"}
    _put(world.shadow, deploy_record_key(DIGEST), json.dumps({**body, **deploy}).encode())
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None
    out = capsys.readouterr().out
    assert said in out and f"step {step} of 10" in out


class _Unanswering(FolderStore):
    def create(self, key: str, data: bytes, sha256: str) -> None:
        raise StoreUnavailable(key, "no answer")


def _health() -> promotion.Health:
    return promotion.Health(DIGEST, {"shadow": (RUN,)}, {"shadow": 1}, True, {}, {})


def test_a_promotion_record_that_cannot_be_created_refuses(tmp_path: Path) -> None:
    with pytest.raises(Refused) as refused:
        promotion.promotion_record(_Unanswering(tmp_path), _health(), COMMIT, "9-1", NOW)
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
        promotion.promotion_record(_Vanishing(tmp_path), _health(), COMMIT, "9-1", NOW)
    assert refused.value.reason is Reason.CHECK_FAILED
    assert "a run before created is gone" in refused.value.why


@pytest.mark.parametrize("kept", [{"digest": OLDER}, None], ids=["another-digest", "not-json"])
def test_a_kept_promotion_record_naming_another_or_no_digest_refuses(tmp_path: Path, kept) -> None:
    # A record written between step 2 and step 9, which only a hand write can be.
    paper = FolderStore(tmp_path)
    data = b"not json" if kept is None else json.dumps(kept).encode()
    _put(paper, promotion_record_key(DIGEST), data)
    with pytest.raises(Refused) as refused:
        promotion.promotion_record(paper, _health(), COMMIT, "9-1", NOW)
    assert refused.value.reason is Reason.CHECK_FAILED
    assert "kept for the digest names another digest" in refused.value.why


def test_a_judged_digest_with_no_deploy_record_refuses_at_step_2(world: World, capsys) -> None:
    world.shadow = FolderStore(world.tmp / "no-deploy")
    write_session(world.shadow)
    write_shadow_pin(world.shadow)
    write_deploy(world.shadow, OLDER)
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
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT), ("HEALTHCHECKS_READ_KEY", "k")):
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
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT), ("HEALTHCHECKS_READ_KEY", "k")):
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
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT), ("HEALTHCHECKS_READ_KEY", "k")):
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
    for name, value in (("RUN", "1-1"), ("COMMIT", COMMIT), ("HEALTHCHECKS_READ_KEY", "k")):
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


# -- with no registered sample open on paper, for #693 ------------------------------------


def _shadow_ahead(world: World, **session) -> None:
    """Shadow whose newest finished session ran OLDER, and whose pin names DIGEST after it."""
    world.shadow = FolderStore(world.tmp / "ahead")
    write_session(world.shadow, release=OLDER, **session)
    write_deploy(world.shadow, OLDER)
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)


def test_with_no_sample_open_shadow_s_pin_promotes_with_no_session_on_it(
    world: World, capsys
) -> None:
    world.sample = False
    _shadow_ahead(world)
    # healthchecks.io is never read, so a failing read changes nothing.
    world.checks.fails = True
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["digest"] == DIGEST and record["commit"] == COMMIT
    assert record["waited_for_shadow"] is False
    assert record["sessions"] == {} and record["decisions"] == {}
    assert _pin(world) == DIGEST and world.reports == [None] and world.samples_asked == 2
    out = capsys.readouterr().out
    assert "no registered sample is open on paper, so the run takes shadow's pin" in out
    assert "waits for no shadow session" in out and "10 of 10 steps passed" in out
    assert world.checks.since == []


def test_with_no_sample_open_a_shadow_with_no_finished_session_promotes(world: World) -> None:
    world.sample = False
    world.shadow = FolderStore(world.tmp / "bare")
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    assert _pin(world) == DIGEST and world.reports == [None]


def test_with_a_sample_open_a_later_merge_never_keeps_a_fix_from_paper(
    world: World, capsys
) -> None:
    # Shadow finished a healthy session on OLDER, which holds the fix, and a merge since moved its
    # pin to DIGEST, which has no session. The run takes OLDER and says what it leaves out.
    _shadow_ahead(world)
    run = world.run

    def attested(command: list[str]) -> subprocess.CompletedProcess:
        if command[:3] == ["gh", "attestation", "verify"]:
            assert command[3] == f"oci://ghcr.io/{REPO}@{OLDER}"
            return _done()
        return run(command)

    world.run = attested
    assert world.promote() == 0
    assert _pin(world) == OLDER and world.reports == [None]
    record = json.loads(world.paper.get(promotion_record_key(OLDER)))
    assert record["waited_for_shadow"] is True and record["sessions"] == {"shadow": [RUN]}
    assert f"shadow's pin names {DIGEST}, which this run does not take" in capsys.readouterr().out


LATER = "sha256:" + "7" * 64


def test_with_a_sample_open_a_holiday_s_run_never_keeps_a_fix_from_paper(world: World) -> None:
    # A later release ran only the market holiday after the healthy session.
    _only_session(world, run="2026-12-23", at=datetime(2026, 12, 23, 20, 40, tzinfo=UTC))
    write_holiday(world.shadow, CHRISTMAS, plan_release=LATER, stop_release=LATER)
    names, now = ["shadow"], datetime(2026, 12, 26, 2, tzinfo=UTC)
    said = f"shadow's session 2026-12-25 on {LATER}, which held no decision"
    found = promotion.newest_digest(world.shadow, names, now)
    assert found == promotion.Newest(DIGEST, "shadow's session 2026-12-23", (said,))


@pytest.mark.parametrize(
    ("day", "pinged"),
    [
        (date(2026, 11, 27), True), (CHRISTMAS, False),
        (promotion.load_sessions().last + timedelta(days=1), True),
    ],
    ids=["early-close", "holiday-with-no-ping", "day-past-the-session-table"],
)  # fmt: skip
def test_with_a_sample_open_a_run_that_may_have_lost_its_day_is_never_passed_over(
    world: World, day: date, pinged: bool
) -> None:
    before = day - timedelta(days=2)
    at = datetime(before.year, before.month, before.day, 20, 40, tzinfo=UTC)
    _only_session(world, run=before.isoformat(), at=at)
    ended, run = at + timedelta(days=2), day.isoformat()
    plan = Plan(
        format=1, deployment="shadow", run=run, mode=Mode.SHADOW, release=LATER,
        decisions=(), pings=(ended,) if pinged else (),
    )  # fmt: skip
    _put(world.shadow, plan_key("shadow", run), encode(plan))
    stop = RunStop(format=1, deployment="shadow", run=run, release=LATER, stopped_at=ended)
    _put(world.shadow, run_stop_key("shadow", run), encode(stop))
    found = promotion.newest_digest(world.shadow, ["shadow"], ended + timedelta(hours=6))
    assert found == promotion.Newest(LATER, f"shadow's session {run}", ())


def test_with_a_sample_open_a_release_that_lost_a_day_s_decisions_is_never_passed_over(
    world: World, capsys
) -> None:
    # 2026-12-04 was a full trading day, so its plan with no decision is that release's fault.
    write_holiday(
        world.shadow, date(2026, 12, 4), (AT + timedelta(days=1),),
        plan_release=LATER, stop_release=LATER,
    )  # fmt: skip
    assert world.promote() == 0
    assert _pin(world) is None and world.reports == [None]
    out = capsys.readouterr().out
    assert "step 3 of 10 waits" in out and "session 2026-12-04's plan holds no decision" in out


def test_with_a_sample_open_a_drilled_session_never_keeps_a_fix_from_paper(
    world: World, capsys
) -> None:
    after = AT + timedelta(days=1)
    write_session(world.shadow, run="2026-12-04", at=after, release=OLDER)
    key = write_drill(world.shadow, session="2026-12-04", digest=OLDER)
    write_shadow_pin(world.shadow, OLDER)
    assert world.promote() == 0
    assert _pin(world) == DIGEST and world.reports == [None]
    out = capsys.readouterr().out
    assert f"last finished a session on, {DIGEST}" in out
    assert (
        f"passes over shadow's session 2026-12-04 on {OLDER}, which a drill halted, by {key}" in out
    )
    assert f"shadow's pin names {OLDER}, which this run does not take" in out


def test_where_every_session_was_drilled_the_newest_release_waits(world: World, capsys) -> None:
    after = AT + timedelta(days=1)
    write_session(world.shadow, run="2026-12-04", at=after, release=OLDER)
    write_drill(world.shadow, session="2026-12-04", digest=OLDER)
    write_drill(world.shadow, at=DRILLED_AT + timedelta(hours=1))
    found = promotion.newest_digest(world.shadow, ["shadow"], NOW + timedelta(days=1))
    assert (found.digest, found.session, len(found.passed)) == (OLDER, None, 2)
    assert world.promote() == 0 and _pin(world) is None
    out = capsys.readouterr().out
    assert "step 3 of 10 waits" in out and out.count("pass: it passes over shadow's session") == 2


def test_with_a_sample_open_a_later_run_with_no_plan_refuses(world: World) -> None:
    stop = RunStop(
        format=1, deployment="shadow", run="2026-12-04", release=LATER,
        stopped_at=AT + timedelta(days=1),
    )  # fmt: skip
    _put(world.shadow, run_stop_key("shadow", "2026-12-04"), encode(stop))
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def test_a_drill_that_halts_nothing_never_passes_over_its_session(world: World) -> None:
    assert not DRILLS["push-topic"].halts
    write_drill(world.shadow, "push-topic")
    found = promotion.newest_digest(world.shadow, ["shadow"], NOW)
    assert found == promotion.Newest(DIGEST, "shadow's session 2026-12-03", ())


def test_which_prints_the_release_a_run_by_hand_would_take(
    world: World, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(SCRIPT, "_client", lambda name: name)
    monkeypatch.setattr(
        "ithildinruntime.adapters.s3.S3Store",
        lambda client, bucket: {SCRIPT.SHADOW.bucket: world.shadow}[bucket],
    )
    before = set(world.shadow.list("", None))
    assert SCRIPT.main(["--which"], now=lambda: NOW) == 0
    held = f"release {DIGEST}\ncommit {COMMIT}\n"
    assert capsys.readouterr().out == f"from shadow's session 2026-12-03\n{held}"
    assert SCRIPT.main(["--which"], now=lambda: NOW + timedelta(days=30)) == 1
    assert "no release: shadow has finished no run since" in capsys.readouterr().out
    assert set(world.shadow.list("", None)) == before
    key = write_drill(world.shadow)
    assert SCRIPT.main(["--which"], now=lambda: NOW) == 0
    assert capsys.readouterr().out == (
        f"passed over shadow's session 2026-12-03 on {DIGEST}, which a drill halted, by {key}\n"
        f"from no session that counts, so a run would wait\n{held}"
    )
    write_session(world.shadow, run="2026-12-04", at=AT + timedelta(days=1), release=LATER)
    assert SCRIPT.main(["--which"], now=lambda: NOW + timedelta(days=1)) == 1
    assert "no release: shadow holds no deploy record" in capsys.readouterr().out


def test_with_a_sample_open_a_shadow_that_finished_no_session_waits(world: World, capsys) -> None:
    world.shadow = FolderStore(world.tmp / "none")
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    assert _pin(world) is None and world.reports == [None]
    assert "shadow has finished no run since" in capsys.readouterr().out


def test_with_a_sample_open_a_difference_in_a_run_with_no_stop_holds_the_digest(
    world: World, capsys
) -> None:
    # The run was lost after its comparison stored a difference, so the counts leave it out.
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


def test_4_an_open_sample_holds_a_release_and_pages_nothing(world: World, capsys) -> None:
    _paper_on_older(world)
    plant_sample(world.paper)
    world.samples_read, world.reason = True, ""
    held = {key: world.paper.get(key) for key in world.paper.list("", None)}
    # Shadow is healthy on the release, which would otherwise promote it.
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == OLDER
    assert {key: world.paper.get(key) for key in world.paper.list("", None)} == held
    out = capsys.readouterr().out
    assert "step 1 of 10 waits" in out and "chan-1: it has opened and has not ended" in out
    assert "for the owner to dispatch this job with a reason" in out
    assert "nothing pages" in out and "::error::" not in out


def test_4_a_sample_that_ended_holds_nothing(world: World) -> None:
    _paper_on_older(world)
    plant_sample(world.paper, ended=True)
    world.samples_read, world.reason = True, ""
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == DIGEST
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["reason"] is None and record["replay_owed"] == [] and record["commits"] == []


def test_a_sample_whose_record_cannot_be_read_holds_the_release_and_pages(
    world: World, capsys
) -> None:
    _paper_on_older(world)
    _put(world.paper, sample_opened_key("paper1", "chan-1"), b"{")
    world.samples_read, world.reason = True, ""
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) == OLDER
    assert "step 1 of 10 refused, for read-failed" in capsys.readouterr().out
    # The owner's fix still goes on, and owes the sample a replay.
    world.reason = "a fix to the gate"
    assert world.promote() == 0 and _pin(world) == DIGEST
    (owed,) = json.loads(world.paper.get(promotion_record_key(DIGEST)))["replay_owed"]
    assert owed["registration"] == "chan-1" and "could not be read" in owed["why"]


def test_4_a_named_fix_reaches_paper_while_a_sample_is_open(world: World, capsys) -> None:
    _paper_on_older(world)
    plant_sample(world.paper)
    world.samples_read, world.reason = True, "the gate let a stale quote through"
    fix, other = "d" * 40, "e" * 40
    world.logged = f"{fix} fix(risk): refuse a stale quote (#1)\n{other} docs: a page (#2)\n"
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == DIGEST
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["reason"] == "the gate let a stale quote through"
    assert record["replay_owed"] == [
        {"registration": "chan-1", "why": "it has opened and has not ended"}
    ]
    assert record["replaced"] == OLDER and record["commits"] == [fix, other]
    assert world.ranges == [f"{'b' * 40}..{COMMIT}"]
    # Shadow's health still decides, as it does for every release while a sample is open.
    assert record["waited_for_shadow"] is True and record["sessions"] == {"shadow": [RUN]}
    out = capsys.readouterr().out
    assert "carries 2 commits" in out and f"  {fix} fix(risk): refuse a stale quote (#1)" in out


def test_a_named_fix_on_an_unhealthy_shadow_waits(world: World) -> None:
    _paper_on_older(world)
    world.checks.last_ping = None
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) == OLDER


@pytest.mark.parametrize("answer", [(128, ""), (0, "--output=x a subject\n")])
def test_commits_git_cannot_list_refuse_the_named_fix(world: World, capsys, answer) -> None:
    _paper_on_older(world)
    code, out = answer
    git = world.git_or_log
    world.git_or_log = lambda args: _done(code, out) if args[0] == "log" else git(args)
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) == OLDER
    assert "step 4 of 10" in capsys.readouterr().out


def test_a_commit_s_subject_never_starts_a_line_of_its_own(world: World, capsys) -> None:
    _paper_on_older(world)
    world.logged = f"{'d' * 40} fix\r::error::x\x0b::error::y\u2028::error::z\n"
    world.logged += f"{'e' * 40} fix ##[stop-commands]planted\n"
    assert world.promote() == 0
    out = capsys.readouterr().out
    assert f"  {'d' * 40} fix?::error::x?::error::y?::error::z\n" in out
    # The runner reads its older form of a command anywhere in a line.
    assert "## [stop-commands]planted" in out and "##[" not in out


@pytest.mark.parametrize("reason", ["", "a fix to the gate"], ids=["night", "by-hand"])
@pytest.mark.parametrize("unread", [False, True], ids=["opened", "unread"])
def test_a_sample_that_opens_while_the_run_reads_keeps_its_release(
    world: World, monkeypatch, capsys, reason: str, unread: bool
) -> None:
    _paper_on_older(world)
    world.samples_read, world.reason = True, reason
    job = world.job()
    host_files = job.host_files

    def read_then_open() -> None:
        host_files()
        if unread:
            _put(world.paper, sample_opened_key("paper1", "chan-1"), b"{")
        else:
            plant_sample(world.paper)

    monkeypatch.setattr(job, "host_files", read_then_open)
    assert job() == (1 if unread else 0)
    assert world.reports == [Reason.READ_FAILED if unread else None] and _pin(world) == OLDER
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))
    out = capsys.readouterr().out
    assert "step 8 of 10" in out and "It opened, or stopped reading, while the run read" in out


def test_a_second_sample_that_opens_while_a_run_by_hand_reads_keeps_its_release(
    world: World, monkeypatch, capsys
) -> None:
    _paper_on_older(world)
    world.samples_read = True
    plant_sample(world.paper)
    job = world.job()
    host_files = job.host_files

    def read_then_open() -> None:
        host_files()
        _put(world.paper, sample_opened_key("paper1", "chan-2"), b"{")

    monkeypatch.setattr(job, "host_files", read_then_open)
    assert job() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) == OLDER
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))
    out = capsys.readouterr().out
    assert "step 8 of 10" in out and "chan-2: its opening could not be read" in out


@pytest.mark.parametrize("changed", ["replaced", "commits"])
def test_a_record_that_names_another_replay_refuses(world: World, capsys, changed: str) -> None:
    # A run by hand wrote its record and its pin write failed, and paper or the list has moved.
    _paper_on_older(world)
    world.pin_fails = True
    assert world.promote() == 1 and _pin(world) == OLDER
    world.pin_fails = False
    if changed == "commits":
        world.logged = f"{'d' * 40} fix: another (#3)\n"
    else:
        other = "sha256:" + "7" * 64
        write_deploy(world.shadow, other, commit="b" * 40, at="2026-12-01T14:00:00Z")
        world.put_pin((json.dumps({"digest": other}) + "\n").encode())
    assert world.promote() == 1
    assert world.reports[-1] is Reason.CHECK_FAILED and _pin(world) != DIGEST
    assert "does not hold the replay" in capsys.readouterr().out


def test_the_dispatch_s_reason_reaches_the_run(monkeypatch) -> None:
    given = {}

    class Recorded:
        def __init__(self, *args, **named) -> None:
            given.update(named)

        def __call__(self) -> int:
            return 0

    for name, value in (("RUN", "9-1"), ("HEALTHCHECKS_READ_KEY", "k"), ("COMMIT", COMMIT)):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(SCRIPT, "runs_main_head", lambda repo, commit: True)
    monkeypatch.setattr(SCRIPT, "_client", lambda name: None)
    monkeypatch.setattr("ithildinruntime.adapters.s3.S3Store", lambda client, bucket: None)
    monkeypatch.setattr(SCRIPT, "Promote", Recorded)
    sunday = datetime(2026, 12, 6, 19, 40, tzinfo=UTC)
    longest = "r" * 1_000
    for typed, read in (("  a fix ", "a fix"), ("   ", ""), (longest, longest)):
        monkeypatch.setenv("REASON", typed)
        assert SCRIPT.main([REPO], now=lambda: sunday) == 0
        assert given["reason"] == read


def test_a_record_from_before_the_sample_never_hides_a_replay_owed(world: World, capsys) -> None:
    # Paper took DIGEST, went back to OLDER by hand, and a sample then opened on OLDER.
    _put(
        world.paper,
        promotion_record_key(DIGEST),
        json.dumps({"format": 1, "digest": DIGEST, "replay_owed": []}).encode(),
    )
    _paper_on_older(world)
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) == OLDER
    assert "`ithildin pin set`, which records the replay" in capsys.readouterr().out


def test_a_kept_record_that_owes_another_sample_never_hides_this_one_s_replay(
    world: World, capsys
) -> None:
    # The first run's pin write failed, its sample ended, and another opened on the same release.
    _paper_on_older(world)
    world.pin_fails = True
    assert world.promote() == 1
    world.samples = lambda: (dataclasses.replace(OPEN, registration="a-later-1"),)
    world.pin_fails = False
    assert world.promote() == 1 and _pin(world) == OLDER
    assert world.reports[-1] is Reason.CHECK_FAILED
    assert "does not hold the replay" in capsys.readouterr().out


def test_a_named_fix_whose_pin_write_failed_goes_on_from_its_own_record(world: World) -> None:
    _paper_on_older(world)
    world.pin_fails = True
    assert world.promote() == 1 and _pin(world) == OLDER
    world.pin_fails = False
    assert world.promote() == 0 and _pin(world) == DIGEST


def test_a_reason_with_no_sample_open_is_kept_and_owes_nothing(world: World) -> None:
    world.sample = False
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["reason"] == "a fix to the gate" and record["replay_owed"] == []


def test_a_counted_session_with_a_halt_is_printed_and_holds_nothing_back(
    world: World, capsys
) -> None:
    world.shadow = FolderStore(world.tmp / "two")
    write_session(world.shadow, earlier=(AT - timedelta(hours=1),))
    write_deploy(world.shadow)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0 and _pin(world) == DIGEST
    said = f"shadow's {RUN} counts with 1 decision that halted, and no drill record names it"
    assert said in capsys.readouterr().out


def test_a_drilled_session_s_halts_are_never_said_to_have_no_drill(world: World, capsys) -> None:
    before = AT - timedelta(days=1)
    write_session(world.shadow, run="2026-12-02", at=before, earlier=(before - timedelta(hours=1),))
    write_drill(world.shadow, session="2026-12-02")
    assert world.promote() == 0 and _pin(world) == DIGEST
    out = capsys.readouterr().out
    assert "the counts leave out" in out and "no drill record names it" not in out


def test_a_release_taken_during_a_sample_owes_its_replay_where_paper_has_no_pin(
    world: World,
) -> None:
    assert _pin(world) is None and world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert [one["registration"] for one in record["replay_owed"]] == [OPEN.registration]
    assert record["replaced"] is None and record["commits"] == []


def test_one_unread_record_beside_a_readable_one_pages(world: World, capsys) -> None:
    _paper_on_older(world)
    plant_sample(world.paper)
    _put(world.paper, sample_opened_key("paper1", "chan-2"), b"{")
    world.samples_read, world.reason = True, ""
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) == OLDER
    out = capsys.readouterr().out
    assert "chan-1: it has opened" in out and "chan-2: its opening could not be read" in out


def test_a_replaced_release_whose_commit_git_cannot_read_refuses(world: World, capsys) -> None:
    write_deploy(world.shadow, OLDER, commit="--output=x")
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    assert world.promote() == 1
    assert world.reports == [Reason.READ_FAILED] and _pin(world) == OLDER and world.ranges == []
    assert "names no commit id git reads" in capsys.readouterr().out


def test_a_session_with_no_halt_prints_no_line(world: World, capsys) -> None:
    assert world.promote() == 0
    assert "no drill record names it" not in capsys.readouterr().out


@pytest.mark.parametrize("reason", ["r" * 1_001, "two\nlines", "a \x1b[31m color"])
def test_a_reason_the_record_cannot_keep_on_one_line_promotes_nothing(
    monkeypatch, capsys, reason: str
) -> None:
    for name, value in (("RUN", "9-1"), ("HEALTHCHECKS_READ_KEY", "k"), ("COMMIT", COMMIT)):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("REASON", reason)
    assert SCRIPT.main([REPO], now=lambda: pytest.fail("the run went on")) == 1
    assert "one-line reason" in capsys.readouterr().out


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
def test_with_no_sample_open_a_comparison_that_does_not_match_holds_the_digest(
    world: World, capsys, session
) -> None:
    world.sample = False
    _only_session(world, **session)
    write_shadow_pin(world.shadow)
    assert world.promote() == 0
    # The hold pages nothing, because the comparison pages each difference and its own halt.
    assert world.reports == [None] and _pin(world) is None
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))
    out = capsys.readouterr().out
    assert "step 3 of 10 waits" in out and "nothing pages" in out


def test_with_no_sample_open_a_decision_the_comparison_leaves_out_holds_the_digest(
    world: World, capsys
) -> None:
    world.sample = False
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
    assert "does not match 1 of 2 decisions" in capsys.readouterr().out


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
def test_with_no_sample_open_a_session_with_no_difference_stored_holds_nothing(
    world: World, session
) -> None:
    world.sample = False
    _only_session(world, **session)
    write_shadow_pin(world.shadow)
    # A missing ping, which would keep the digest waiting while a sample is open, holds nothing.
    world.checks.last_ping = None
    assert world.promote() == 0
    assert _pin(world) == DIGEST and world.reports == [None]


def test_with_no_sample_open_a_session_whose_comparison_was_never_stored_holds_the_digest(
    world: World, capsys
) -> None:
    world.sample = False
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
    with pytest.raises(promotion.NotYet, match="does not match 1 of 1 decisions"):
        promotion.differences(shadow, ["shadow"], DIGEST)
    matched = FolderStore(tmp_path / "matched")
    write_deploy(matched, at="2026-12-02T14:00:00Z")
    write_session(matched, run="2026-12-02", at=AT - timedelta(days=1))
    write_session(matched)
    promotion.differences(matched, ["shadow"], DIGEST)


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
    with pytest.raises(promotion.NotYet, match="does not match 2 of 2 decisions"):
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
    with pytest.raises(promotion.NotYet, match="does not match 1 of 1 decisions"):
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
    with pytest.raises(promotion.NotYet, match="does not match 1 of 1 decisions"):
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
    # The run is 40 days after the deploy, far past the 14 days a sample's health reads.
    shadow = FolderStore(tmp_path / "old")
    write_deploy(shadow, at="2026-10-01T14:00:00Z")
    write_session(shadow, run="2026-10-02", at=datetime(2026, 10, 2, 20, 40, tzinfo=UTC),
                  end=Compared.DIFFERS)  # fmt: skip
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
def test_with_no_sample_open_a_shadow_pin_that_names_no_digest_refuses(
    world: World, capsys, pin, reason: Reason, said: str
) -> None:
    world.sample = False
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


def test_with_no_sample_open_a_shadow_rolled_back_never_takes_paper_back(
    world: World, capsys
) -> None:
    world.sample = False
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
        REPO, "9-1", world.shadow, world.paper, world.checks, world.put_pin,
        world.reports.append, run=world.run, read_apply=world.read_apply, now=lambda: NOW,
        git=lambda args: world.git(args),
    )  # fmt: skip
    assert job() == 0
    # Step 1 asks, and step 8 again just before the writes.
    assert asked == [(world.paper, "paper1")] * 2
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["waited_for_shadow"] is False
