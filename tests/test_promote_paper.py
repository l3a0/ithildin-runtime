"""Paper's promotion job, for #398: a promotion, each refusal, a re-run, and the job.

scripts/promote_paper.py runs only on promote.yml's schedule, with the promotion role, so no
pull request runs it. These drive it over two folder stores standing in for shadow's and
paper's buckets, a stand-in for healthchecks.io's read-only API, and one for gh, and write
every record shadow's runtime writes with the runtime's own types and encoder, so a renamed
field fails here. One records every call a promotion makes to either store, and holds each
against the promotion role's policy file and shadow's bucket's grant, so a step that starts a
new read fails here rather than on paper's first night.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    BlobHeader,
    BlobMissing,
    BlobRef,
    DecisionResult,
    HaltRecord,
    KeyExists,
    Lease,
    Mode,
    OutputFile,
    Plan,
    PlanDecision,
    RunHalt,
    RunStop,
    StoreUnavailable,
    account_lease_key,
    blocked_record_key,
    deploy_record_key,
    encode,
    encode_output,
    kill_switch_key,
    loss_stop_key,
    output_key,
    override_key,
    overrides_prefix,
    plan_key,
    promotion_record_key,
    release_pin_key,
    result_key,
    run_halt_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.monitoring.replay import Compared, DecisionCompared, ReplayResult
from ithildinruntime.runtime import promotion
from ithildinruntime.runtime.promotion import Check, Reason, Refused

ROOT = Path(__file__).resolve().parents[1]
REPO = "l3a0/ithildin-runtime"
DIGEST = "sha256:" + "d" * 64
OLDER = "sha256:" + "0" * 64
COMMIT = "c" * 40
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
) -> None:
    """One finished shadow session, as shadow's runtime stores it.

    Its last decision is at `at`, with a data result and the comparison. `earlier` adds
    decisions before it with no result of their own, and `pings` adds ping-only times.
    """
    decisions = () if no_decisions else (*earlier, at)
    plan = Plan(
        format=1, deployment="shadow", run=run, mode=Mode.SHADOW,
        release=plan_release or release,
        decisions=tuple(PlanDecision(t, ("chan_bollinger",)) for t in decisions), pings=pings,
    )  # fmt: skip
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
    _put(shadow, result_key("shadow", run, at, REPLAY_STAGE), encode(result))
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
        write_session(self.shadow)
        write_deploy(self.shadow)

    def run(self, command: list[str]) -> subprocess.CompletedProcess:
        if command[:3] == ["gh", "attestation", "verify"]:
            assert command == [
                "gh", "attestation", "verify", f"oci://ghcr.io/{REPO}@{DIGEST}",
                "--repo", REPO,
                "--signer-workflow", f"{REPO}/.github/workflows/sign.yml",
                "--source-ref", "refs/heads/main",
                "--source-digest", COMMIT,
            ]  # fmt: skip
            return _done(self.attested)
        if command[:3] == ["gh", "api", "--paginate"]:
            return _done(out=json.dumps({"files": self.files}))
        raise AssertionError(command)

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
        )  # fmt: skip

    def promote(self) -> int:
        return self.job()()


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
    assert _pin(world) == DIGEST and world.reports == [None]
    assert "11 of 11 steps passed" in capsys.readouterr().out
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

    def get(self, key: str) -> bytes:
        if key == self.hidden:
            raise BlobMissing(key, "missing")
        return super().get(key)


def _hide(world: World, key: str) -> None:
    world.shadow = _Hiding(world.tmp / "hiding", key)
    write_session(world.shadow)
    write_deploy(world.shadow)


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


def _checks_fail(world: World) -> None:
    world.checks.fails = True


@pytest.mark.parametrize(
    ("breaks", "reason", "said"),
    [
        (_set_switch, Reason.NOT_CLEAR, "paper's kill switch is set"),
        (_override, Reason.NOT_CLEAR, "an override not yet applied"),
        (_lost_lease, Reason.NOT_CLEAR, "held past its expiry"),
        (_halt, Reason.NOT_CLEAR, "open halts"),
        (_loss_stop, Reason.NOT_CLEAR, "paper's loss stop has fired"),
        (_block_shadow, Reason.BLOCKED, "ithildin-runtime-shadow's bucket"),
        (_block_paper, Reason.BLOCKED, "ithildin-runtime-paper's bucket"),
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
    ],
)
def test_each_refusal_writes_nothing_and_reports_its_reason(
    world: World, capsys, breaks, reason: Reason, said: str
) -> None:
    breaks(world)
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert said in out and f"refused, for {reason}" in out
    assert world.reports == [reason]
    assert world.pins == [] and _pin(world) is None
    with pytest.raises(BlobMissing):
        world.paper.get(promotion_record_key(DIGEST))


def test_a_block_that_lands_between_the_two_reads_refuses(world: World, monkeypatch) -> None:
    job = world.job()
    clear = job.clear

    def clear_then_block() -> None:
        clear()
        _block_paper(world)

    monkeypatch.setattr(job, "clear", clear_then_block)
    assert job() == 1
    assert world.reports == [Reason.BLOCKED] and _pin(world) is None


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
    # A newer session on another digest, not yet healthy on its own, takes the run: the
    # older digest shadow has moved past is never promoted over it.
    write_session(
        world.shadow,
        run="2026-12-04",
        at=AT + timedelta(days=1),
        release=OLDER,
        end=Compared.DIFFERS,
    )
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None


def _only_session(world: World, **session) -> None:
    """Shadow holding one session, written with these changes, and its deploy record."""
    world.shadow = FolderStore(world.tmp / "only")
    write_session(world.shadow, **session)
    write_deploy(world.shadow)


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
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None
    assert "comparison is not one this checkout reads" in capsys.readouterr().out


def test_a_halted_decision_counts_toward_no_decision(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.shadow = FolderStore(tmp_path / "halted")
    write_session(world.shadow, halted=True)
    write_deploy(world.shadow)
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

    def __call__(self, url: str, key: str) -> bytes:
        assert key == "read-only"
        self.urls.append(url)
        found = self.flips if "/flips/" in url else self.checks
        if isinstance(found, Exception):
            raise found
        return json.dumps(found).encode()


def _check(name: str = CHECK, last: str | None = "2026-12-03T20:40:05+00:00") -> dict:
    return {"name": name, "unique_key": "a1b2c3", "status": "up", "last_ping": last, "n_pings": 9}


def test_healthchecks_reads_one_check_by_name_and_its_downs() -> None:
    answers = Answers(
        {"checks": [_check(), _check("ithildin-paper-paper")]},
        [
            {"timestamp": "2026-12-03T20:41:00+00:00", "up": 0},
            {"timestamp": "2026-12-03T20:50:00+00:00", "up": 1},
        ],
    )
    api = SCRIPT.Healthchecks("read-only", answers)
    check = api.find(CHECK)
    assert check == Check(CHECK, "a1b2c3", datetime(2026, 12, 3, 20, 40, 5, tzinfo=UTC))
    assert api.downs(check, AT) == [datetime(2026, 12, 3, 20, 41, tzinfo=UTC)]
    assert (
        answers.urls[1]
        == f"{SCRIPT.HEALTHCHECKS}/checks/a1b2c3/flips/?start={int(AT.timestamp()) - 1}"
    )


@pytest.mark.parametrize(
    "answers",
    [
        Answers({"checks": []}, []),
        Answers({"checks": [_check(), _check()]}, []),
        Answers(OSError("no answer"), []),
        Answers({"checks": [_check(last="yesterday")]}, []),
        Answers({"checks": [_check()]}, [{"timestamp": "x", "up": 0}]),
        Answers({"checks": [_check()]}, {"flips": []}),
        Answers({"checks": [{**_check(), "unique_key": "../x"}]}, []),
        Answers({"checks": [_check()]}, OSError("401 for key hc-read-123456789012")),
    ],
    ids=["none", "two", "no-answer", "bad-last-ping", "bad-flip", "not-a-list", "path", "leak"],
)
def test_a_read_of_healthchecks_that_fails_refuses(answers: Answers) -> None:
    api = SCRIPT.Healthchecks("read-only", answers)
    with pytest.raises(Refused) as refused:
        api.downs(api.find(CHECK), AT)
    assert refused.value.reason is Reason.READ_FAILED
    # A refusal names the read, never healthchecks.io's own words, which can carry a key.
    assert "123456789012" not in str(refused.value) and "../" not in answers.urls[-1]


def test_a_down_at_the_session_s_first_expected_time_counts() -> None:
    answers = Answers({"checks": [_check()]}, [{"timestamp": AT.isoformat(), "up": 0}])
    api = SCRIPT.Healthchecks("read-only", answers)
    assert api.downs(api.find(CHECK), AT) == [AT]
    assert api.downs(api.find(CHECK), AT + timedelta(seconds=1)) == []


def test_the_job_names_the_role_s_keys() -> None:
    # The bootstrap's policy grants these, and infra/modules/bootstrap's tests pin it.
    assert promotion_record_key(DIGEST) == f"release/promotions/{DIGEST}.json"
    assert overrides_prefix("paper1") == "accounts/paper1/overrides/"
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


def test_the_workflow_masks_the_account_id() -> None:
    (job,) = _promote_job()["jobs"].values()
    (login,) = [s for s in job["steps"] if "configure-aws-credentials" in s.get("uses", "")]
    assert login["with"]["mask-aws-account-id"] is True


def test_the_workflow_runs_the_script_on_its_schedule_alone() -> None:
    loaded = _promote_job()
    # PyYAML reads the key `on` as True.
    assert set(loaded[True]) == {"schedule"}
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


def _strategy_halt(world: World) -> None:
    key = "accounts/paper1/strategies/chan_bollinger/halts/alpha-20261203T204000Z-01.json"
    _put(world.paper, key, b"{}")


def _cleared_halt(world: World) -> None:
    # A person cleared the halt, naming a release blob, so the release test reads the caps,
    # then the blob, and the journal's entries.
    from ithildinruntime.core.keys import account_halt_key, halt_firing_of
    from ithildinruntime.journal import ClearEntry, Journal
    from tests.support.journals import BY, opening

    key = account_halt_key("paper1", "execution", "recover", AT, 1)
    halt = halt_firing_of(key, "paper1")
    _put(world.paper, key, b"{}")
    _put(world.paper, "accounts/paper1/caps.json", b"{}")
    blob = b'{"account": "paper1"}'
    _put(world.paper, f"accounts/paper1/releases/{sha256_of(blob)}.json", blob)
    journal = Journal(world.paper, "paper1", "f" * 32)
    _, view = journal.record(journal.view(), opening(account="paper1"), AT)
    journal.record(view, ClearEntry(halt, sha256_of(blob), "the drill is done", BY), AT)


@pytest.mark.parametrize("setup", [None, _strategy_halt, _halt, _cleared_halt, _block_paper])
def test_every_call_a_promotion_makes_is_one_the_role_and_shadows_bucket_grant(
    world: World, setup
) -> None:
    from tests.test_shadow_bootstrap import PAPER_POLICIES, _list, allowed

    calls = {"shadow": [], "paper": []}
    if setup is not None:
        setup(world)
    world.shadow = Recording(world.shadow, calls["shadow"])
    world.paper = Recording(world.paper, calls["paper"])
    world.promote()
    assert calls["shadow"] and calls["paper"]
    if setup is None:
        assert ("s3:PutObject", promotion_record_key(DIGEST)) in calls["paper"]
    if setup is _cleared_halt:
        read = [key for action, key in calls["paper"] if action == "s3:GetObject"]
        assert "accounts/paper1/caps.json" in read
        assert any(k.startswith("accounts/paper1/releases/") for k in read)
        assert any(k.startswith("journal/paper1/") for k in read)
    shadow_reads = _list(ROOT / "infra" / "shadow" / "bucket" / "main.tf", "promotion_reads")
    for where, made in calls.items():
        bucket = f"arn:aws:s3:::ithildin-runtime-{where}"
        for action, key in made:
            resource = bucket if action == "s3:ListBucket" else f"{bucket}/{key}"
            assert allowed("promotion", action, resource, folder=PAPER_POLICIES), (where, key)
            if where == "shadow" and action == "s3:GetObject":
                patterns = [f"{bucket}/{k}" for k in shadow_reads]
                assert _matches(patterns, resource), key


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


@pytest.mark.parametrize(
    ("bucket", "gets", "lists", "said"),
    [
        ("paper", ("accounts/paper1/stop.json",), (), "paper's loss stop could not be read"),
        ("paper", ("accounts/paper1/switch.json",), (), "paper's kill switch could not be read"),
        ("paper", (), ("journal/paper1/",), "paper's journal could not be read"),
        ("paper", (), ("accounts/paper1/halts/",), "paper's halts could not be listed"),
        ("paper", (), ("accounts/paper1/overrides/",), "paper's overrides could not be listed"),
        ("paper", ("leases/accounts/paper1.json",), (), "paper's lease could not be read"),
        ("shadow", (f"runs/shadow/{RUN}/halt.json",), (), "run halt could not be read"),
    ],
    ids=["loss-stop", "kill-switch", "journal", "halts", "overrides", "lease", "run-halt"],
)
def test_a_read_that_fails_refuses_rather_than_reading_as_nothing_stored(
    world: World, capsys, bucket: str, gets: tuple[str, ...], lists: tuple[str, ...], said: str
) -> None:
    failing = Failing(world.tmp / bucket, gets, lists)
    if bucket == "paper":
        world.paper = failing
    else:
        world.shadow = failing
    assert world.promote() == 1
    out = capsys.readouterr().out
    assert said in out and f"refused, for {Reason.READ_FAILED}" in out
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def test_a_lease_this_checkout_cannot_read_refuses(world: World, capsys) -> None:
    _put(world.paper, account_lease_key("paper1"), b"not a lease")
    assert world.promote() == 1
    assert "paper's lease is not one this checkout reads" in capsys.readouterr().out
    assert world.reports == [Reason.READ_FAILED] and _pin(world) is None


def test_the_ping_leg_reads_from_the_session_s_first_expected_time(world: World) -> None:
    world.shadow = FolderStore(world.tmp / "pings")
    write_session(world.shadow, pings=(AT - timedelta(hours=1),))
    write_deploy(world.shadow)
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
    assert world.promote() == 0
    record = json.loads(world.paper.get(promotion_record_key(DIGEST)))
    assert record["decisions"] == {"shadow": 1}


@pytest.mark.parametrize(("expires", "refused"), [(NOW, True), (NOW + timedelta(seconds=1), False)])
def test_a_lease_is_lost_once_its_expiry_has_come(
    world: World, expires: datetime, refused: bool
) -> None:
    lease = Lease(
        format=1, vm="vm", boot="boot", container="c", restart_count=0, handler="h",
        release=OLDER, run="2026-12-03", taken=AT, expires=expires,
        status=None, count=1, owed=False, owed_from=None, owed_expired=None,
    )  # fmt: skip
    _put(world.paper, account_lease_key("paper1"), encode(lease))
    assert world.promote() == (1 if refused else 0)
    assert (_pin(world) is None) is refused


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
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    world.pins.clear()
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) == OLDER
    out = capsys.readouterr().out
    assert f"deploy record of {which} {names}" in out and "step 2 of 11" in out


@pytest.mark.parametrize(
    "deploy",
    [{"digest": "sha256:" + "c" * 64}, {"commit": None}],
    ids=["another-digest", "no-commit"],
)
def test_a_deploy_record_step_4_cannot_read_refuses(world: World, capsys, deploy) -> None:
    # With no pin, step 2 reads no deploy record, so step 4 is the first to read it.
    world.shadow = FolderStore(world.tmp / "step-4")
    write_session(world.shadow)
    body = {"format": 1, "digest": DIGEST, "commit": COMMIT, "at": "2026-12-03T14:00:00Z"}
    _put(world.shadow, deploy_record_key(DIGEST), json.dumps({**body, **deploy}).encode())
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None
    out = capsys.readouterr().out
    assert "names another digest or no commit" in out and "step 4 of 11" in out


class _Unanswering(FolderStore):
    def create(self, key: str, data: bytes, sha256: str) -> None:
        raise StoreUnavailable(key, "no answer")


def _health() -> promotion.Health:
    return promotion.Health(DIGEST, {"shadow": (RUN,)}, {"shadow": 1})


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
    # A record written between step 2 and step 10, which only a hand write can be.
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
    write_deploy(world.shadow, OLDER)
    world.put_pin((json.dumps({"digest": OLDER}) + "\n").encode())
    world.pins.clear()
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) == OLDER
    out = capsys.readouterr().out
    assert "shadow holds no deploy record of the digest" in out and "step 2 of 11" in out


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
    assert "step 2 of 11 refused" in capsys.readouterr().out


def test_what_a_run_reports_is_what_the_check_s_alarms_read() -> None:
    text = (ROOT / "infra/modules/bootstrap/promotion.tf").read_text()
    assert 'metric_name         = "Ran"' in text and 'metric_name         = "Refused"' in text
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
    assert SCRIPT.main([REPO]) == 1
    assert asked == [(REPO, COMMIT)]
    assert "not main's head" in capsys.readouterr().out
    monkeypatch.delenv("COMMIT")
    assert SCRIPT.main([REPO]) == 1 and asked == [(REPO, COMMIT)]


def test_the_apply_check_names_each_job_it_requires(world: World) -> None:
    assert SCRIPT.APPLY_JOBS == ("tofu apply (paper)",)
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.jobs = [
        {"name": "tofu apply (paper)", "status": "completed", "conclusion": "success"},
        {"name": "something else", "status": "completed", "conclusion": "failure"},
    ]
    assert world.promote() == 0 and _pin(world) == DIGEST


# -- paper's VM job ------------------------------------------------------------------------

ROUTES_PASSED = {"name": "tofu apply (paper)", "status": "completed", "conclusion": "success"}
GATE_PASSED = {"name": "paper VM inputs", "status": "completed", "conclusion": "success"}


def _vm(status: str, conclusion: str | None = None) -> dict:
    return {"name": "tofu apply (paper VM)", "status": status, "conclusion": conclusion}


def test_the_vm_job_names_are_infra_yml_s() -> None:
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    names = {job["name"] for job in infra["jobs"].values()}
    assert {SCRIPT.VM_JOB, SCRIPT.VM_INPUTS_JOB, *SCRIPT.APPLY_JOBS} <= names
    assert infra["jobs"]["apply-paper-vm"]["name"] == SCRIPT.VM_JOB
    assert infra["jobs"]["paper-vm-inputs"]["name"] == SCRIPT.VM_INPUTS_JOB


def test_a_push_whose_vm_apply_passed_promotes(world: World) -> None:
    world.files = [{"filename": "host/paper/machine.toml"}]
    world.jobs = [ROUTES_PASSED, GATE_PASSED, _vm("completed", "success")]
    assert world.promote() == 0 and _pin(world) == DIGEST and world.reports == [None]


def test_a_push_that_never_ran_the_vm_job_passes(world: World, capsys) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.jobs = [ROUTES_PASSED, GATE_PASSED, _vm("completed", "skipped")]
    assert world.promote() == 0 and _pin(world) == DIGEST
    assert "changed nothing tofu apply (paper VM) applies" in capsys.readouterr().out


def test_a_push_from_before_the_vm_job_passes(world: World) -> None:
    world.files = [{"filename": "infra/paper/routes.json"}]
    world.jobs = [ROUTES_PASSED]
    assert world.promote() == 0 and _pin(world) == DIGEST


@pytest.mark.parametrize(
    "vm",
    [_vm("completed", "failure"), _vm("completed", "cancelled"), _vm("waiting")],
    ids=["failed", "cancelled", "waits-for-the-owner"],
)
def test_a_vm_apply_that_failed_or_waits_for_the_owner_refuses_and_pages(
    world: World, vm: dict, capsys
) -> None:
    world.files = [{"filename": "host/paper/machine.toml"}]
    world.jobs = [ROUTES_PASSED, GATE_PASSED, vm]
    assert world.promote() == 1
    assert world.reports == [Reason.CHECK_FAILED] and _pin(world) is None
    out = capsys.readouterr().out
    assert "step 6 of 11 refused" in out and "tofu apply (paper VM)" in out


def test_a_skip_because_the_gate_failed_refuses(world: World) -> None:
    world.files = [{"filename": "host/paper/machine.toml"}]
    gate = {**GATE_PASSED, "conclusion": "failure"}
    world.jobs = [ROUTES_PASSED, gate, _vm("completed", "skipped")]
    assert world.promote() == 1 and world.reports == [Reason.CHECK_FAILED]


@pytest.mark.parametrize("status", ["queued", "in_progress", "pending"])
def test_a_vm_apply_still_running_waits(world: World, status: str) -> None:
    world.files = [{"filename": "host/paper/machine.toml"}]
    world.jobs = [ROUTES_PASSED, GATE_PASSED, _vm(status)]
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None


def test_a_vm_job_not_listed_yet_waits(world: World) -> None:
    world.files = [{"filename": "host/paper/machine.toml"}]
    world.jobs = [ROUTES_PASSED, {**GATE_PASSED, "status": "in_progress", "conclusion": None}]
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None
