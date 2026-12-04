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
    Lease,
    Mode,
    OutputFile,
    Plan,
    PlanDecision,
    RunHalt,
    RunStop,
    account_lease_key,
    blocked_record_key,
    deploy_record_key,
    encode,
    encode_output,
    kill_switch_key,
    output_key,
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
) -> None:
    """One finished shadow session of one decision, as shadow's runtime stores it."""
    plan = Plan(
        format=1, deployment="shadow", run=run, mode=Mode.SHADOW, release=release,
        decisions=(PlanDecision(at, ("chan_bollinger",)),), pings=(),
    )  # fmt: skip
    _put(shadow, plan_key("shadow", run), encode(plan))
    halt = (
        HaltRecord(
            reason="a stage halted", cause=None, restart_records=(), found_outputs=(), unstored=()
        )
        if halted
        else None
    )
    data = DecisionResult(header=_header("data", at, run, release), outputs=(), halt=halt)
    _put(shadow, result_key("shadow", run, at, "data"), encode(data))
    replay = ReplayResult(
        session=at.date(), release=replay_release or release, started_at=at, ended_at=at,
        seconds=1, replayed=1, decisions=(DecisionCompared(at, end, "no difference"),),
    )  # fmt: skip
    file = encode_output(
        ReplayResult, OutputFile(_header(REPLAY_STAGE, at, run, release), (replay,), False)
    )
    key = output_key("shadow", run, at, REPLAY_STAGE, REPLAY_OUTPUT)
    stored = replay_bytes or file
    _put(shadow, key, stored)
    result = DecisionResult(
        header=_header(REPLAY_STAGE, at, run, release),
        outputs=(BlobRef(key, sha256_of(stored)),),
        halt=None,
    )
    _put(shadow, result_key("shadow", run, at, REPLAY_STAGE), encode(result))
    stop = RunStop(
        format=1, deployment="shadow", run=run, release=release, stopped_at=at + timedelta(hours=1)
    )
    _put(shadow, run_stop_key("shadow", run), encode(stop))


def write_deploy(shadow: FolderStore, digest: str = DIGEST, commit: str = COMMIT) -> None:
    body = {
        "format": 1,
        "digest": digest,
        "commit": commit,
        "pull_request": 1,
        "run": "1-1",
        "at": "x",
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
        write_session(self.shadow)
        write_deploy(self.shadow)

    def run(self, command: list[str]) -> subprocess.CompletedProcess:
        if command[:3] == ["gh", "attestation", "verify"]:
            assert command[command.index("--source-digest") + 1] == COMMIT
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

    def job(self) -> ModuleType:
        return SCRIPT.Promote(
            REPO, "9-1", self.shadow, self.paper, self.checks, self.put_pin, self.reports.append,
            run=self.run, read_apply=lambda repo, commit: self.jobs, now=lambda: NOW,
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
    _put(world.paper, "accounts/paper1/overrides/" + "b" * 64 + ".json", b"{}")


def _lost_lease(world: World) -> None:
    lease = Lease(
        format=1, vm="vm", boot="boot", container="c", restart_count=0, handler="h",
        release=OLDER, run="2026-12-03", taken=AT, expires=AT + timedelta(minutes=5),
        status=None, count=1, owed=False, owed_from=None, owed_expired=None,
    )  # fmt: skip
    _put(world.paper, account_lease_key("paper1"), encode(lease))


def _halt(world: World) -> None:
    _put(world.paper, "accounts/paper1/halts/execution-recover-20261203T204000Z-01.json", b"{}")


def _no_deploy(world: World) -> None:
    world.shadow = FolderStore(world.tmp / "bare")
    write_session(world.shadow)


def _unattested(world: World) -> None:
    world.attested = 1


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
        (_block_shadow, Reason.BLOCKED, "ithildin-runtime-shadow's bucket"),
        (_block_paper, Reason.BLOCKED, "ithildin-runtime-paper's bucket"),
        (_no_deploy, Reason.CHECK_FAILED, "no deploy record"),
        (_unattested, Reason.CHECK_FAILED, "no attestation by"),
        (_apply_failed, Reason.CHECK_FAILED, "tofu apply (paper) job did not pass"),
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
                from ithildinruntime.core import StoreUnavailable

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
    ],
    ids=["not-compared", "differs", "another-release", "run-halt"],
)
def test_an_unhealthy_session_on_the_digest_keeps_it_waiting(
    world: World, unhealthy, capsys
) -> None:
    unhealthy(world)
    assert world.promote() == 0
    assert "waits" in capsys.readouterr().out
    assert world.reports == [None] and _pin(world) is None


def test_an_unreadable_comparison_keeps_the_digest_waiting(world: World) -> None:
    world.shadow = FolderStore(world.tmp / "unreadable")
    write_session(world.shadow, replay_bytes=b"{}")
    write_deploy(world.shadow)
    assert world.promote() == 0
    assert world.reports == [None] and _pin(world) is None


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
    assert "raised ZeroDivisionError" in capsys.readouterr().out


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
    ],
    ids=["none", "two", "no-answer", "bad-last-ping", "bad-flip", "not-a-list"],
)
def test_a_read_of_healthchecks_that_fails_refuses(answers: Answers) -> None:
    api = SCRIPT.Healthchecks("read-only", answers)
    with pytest.raises(Refused) as refused:
        api.downs(api.find(CHECK), AT)
    assert refused.value.reason is Reason.READ_FAILED


def test_the_job_names_the_role_s_keys() -> None:
    # The bootstrap's policy grants these, and infra/modules/bootstrap's tests pin it.
    assert promotion_record_key(DIGEST) == f"release/promotions/{DIGEST}.json"
    assert promotion.overrides_prefix("paper1") == "accounts/paper1/overrides/"
    assert promotion.check_name("shadow", "shadow") == CHECK
    assert SCRIPT.SHADOW.bucket == "ithildin-runtime-shadow"
    assert SCRIPT.PAPER.bucket == "ithildin-runtime-paper"


def _promote_job() -> dict:
    loaded = yaml.safe_load((ROOT / ".github" / "workflows" / "promote.yml").read_text())
    return loaded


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
