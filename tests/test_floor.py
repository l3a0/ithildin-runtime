"""The confinement floor, for #728: one set of cases through every place that judges it.

host/ithildin_provision.py holds the comparison, `floor_verdict`, and the words a refusal and
the page say, `floor_words`. The pin step judges a pin by when S3 stored it, and each writer
judges a pin it is about to write: scripts/deploy_shadow.py, scripts/promote_paper.py and
scripts/confinement_floor.py's `check` for the routes by hand. So `CASES` runs through the
comparison itself, the pin step's judge and the three writers, and each must agree. The rest
holds S3's dated read, the page of a session below the floor, the record infra.yml writes, and
CI's check of a change.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import subprocess
import sys
import types
import urllib.parse
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.runtime.floor import CONFINEMENT_FLOOR
from ithildinruntime.runtime.promotion import NotYet, Reason, Refused

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> types.ModuleType:
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault(name, module)
        spec.loader.exec_module(module)
        return sys.modules[name]
    finally:
        sys.path.remove(str(ROOT / "scripts"))


provision = _load("ithildin_provision", ROOT / "host" / "ithildin_provision.py")
floor_script = _load("confinement_floor", ROOT / "scripts" / "confinement_floor.py")
deploy_shadow = _load("deploy_shadow", ROOT / "scripts" / "deploy_shadow.py")
promote_paper = _load("promote_paper", ROOT / "scripts" / "promote_paper.py")

DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
COMMIT = "c" * 40
FLOOR_COMMIT = "f" * 40
RAISED = dt.datetime(2026, 12, 10, 21, 0, tzinfo=dt.UTC)
BUCKET = "ithildin-runtime-shadow"
MACHINE = provision.Machine(
    environment="shadow",
    deployment="shadow",
    bucket=BUCKET,
    lake_bucket="lake",
    lake_prefix="lake",
    group="ithildin-shadow-vm",
    hook="ithildin-shadow-launch",
    parameters="/ithildin/shadow/heartbeat",
)


def _done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, out, err)


def _floor(number: int = 3) -> object:
    return provision.Floor(number, FLOOR_COMMIT, RAISED)


def _record(number: int = 3) -> bytes:
    return json.dumps({"format": 1, "floor": number, "commit": FLOOR_COMMIT}).encode()


def _layer(number: int | None) -> dict[str, bytes]:
    text = "version = 1\n" + ("" if number is None else f"floor = {number}\n")
    return {"layer.toml": text.encode()}


# -- one set of cases --------------------------------------------------------------------

# The digest's number, and when its pin was stored, as seconds after the floor rose, or None
# for a pin a writer is about to write. The floor is 3.
GRACE = provision.FLOOR_GRACE.total_seconds()
CASES = [
    pytest.param(3, -3600, "at or above", id="at-the-floor"),
    pytest.param(4, 3600, "at or above", id="above-the-floor-after-it-rose"),
    pytest.param(2, -3600, "below, written before it rose", id="below-written-before"),
    pytest.param(2, GRACE - 1, "below, written before it rose", id="below-inside-the-grace"),
    pytest.param(2, GRACE, "below", id="below-at-the-grace"),
    pytest.param(2, 3600, "below", id="below-written-after"),
    pytest.param(3, None, "at or above", id="writer-at-the-floor"),
    pytest.param(2, None, "below", id="writer-below"),
]


def _written(offset: float | None) -> dt.datetime | None:
    return None if offset is None else RAISED + dt.timedelta(seconds=offset)


@pytest.mark.parametrize(("number", "offset", "verdict"), CASES)
def test_the_comparison(number: int, offset: float | None, verdict: str) -> None:
    assert provision.floor_verdict(number, _floor(), _written(offset)) == verdict


class Store:
    """The two keys the pin step's judge reads, each with S3's time."""

    def __init__(self, pin: str, written: dt.datetime | None, floor: bytes | None) -> None:
        self.held: dict[str, tuple[bytes, dt.datetime]] = {}
        if written is not None:
            self.held["release/pin.json"] = (json.dumps({"digest": pin}).encode(), written)
        if floor is not None:
            self.held[provision.FLOOR_KEY] = (floor, RAISED)
        self.read: list[tuple[str, str]] = []

    def dated(self, bucket: str, key: str) -> tuple[bytes, dt.datetime] | None:
        self.read.append((bucket, key))
        return self.held.get(key)


@pytest.mark.parametrize(("number", "offset", "verdict"), [c for c in CASES if c.values[1]])
def test_the_pin_step(number: int, offset: float, verdict: str) -> None:
    store = Store(DIGEST, _written(offset), _record())
    judge = provision.FloorJudge(MACHINE, store, DIGEST, "the pin")
    if verdict == "below":
        with pytest.raises(provision.LayerRefused) as refused:
            judge(_layer(number))
        said = str(refused.value)
        assert "written after the confinement floor rose" in said
        assert FLOOR_COMMIT in said and provision.FLOOR_STEPS in said
        return
    judge(_layer(number))
    assert judge.below == (None if verdict == "at or above" else (_floor(), number))
    assert (BUCKET, provision.FLOOR_KEY) in store.read


def _writer_outcome(number: int) -> str:
    """What every writer does with a pin of a digest at `number`, against floor 3."""
    return "at or above" if number >= 3 else "below"


@pytest.mark.parametrize(("number", "offset", "verdict"), CASES)
def test_the_routes_by_hand(number: int, offset: float | None, verdict: str, capsys) -> None:
    del offset, verdict

    def run(command: list[str]) -> subprocess.CompletedProcess:
        if command[:3] == ["aws", "s3api", "get-object"]:
            key = command[command.index("--key") + 1]
            out = Path(command[-1])
            if key == provision.FLOOR_KEY:
                out.write_bytes(_record())
                return _done(out=json.dumps({"LastModified": RAISED.isoformat()}))
            if key == f"release/deploys/{DIGEST}.json":
                out.write_text(json.dumps({"digest": DIGEST, "commit": COMMIT}))
                return _done()
            return _done(254, err="An error occurred (NoSuchKey)")
        if command[:2] == ["git", "show"]:
            return _done(out=f"CONFINEMENT_FLOOR = {number}\n")
        raise AssertionError(command)

    code = floor_script.check(BUCKET, DIGEST, run)
    out = capsys.readouterr().out
    if _writer_outcome(number) == "below":
        assert code == 1 and out.startswith("refused: ") and FLOOR_COMMIT in out
        assert "Write no block and no pin." in out
    else:
        assert code == 0 and out.startswith("pass: ")


@pytest.mark.parametrize(("number", "offset", "verdict"), CASES)
def test_the_deploy(number: int, offset: float | None, verdict: str) -> None:
    del offset, verdict
    metrics: list[list[dict]] = []

    def run(command: list[str]) -> subprocess.CompletedProcess:
        if command[:2] == ["git", "show"]:
            assert command[2] == f"{COMMIT}:{provision.FLOOR_SOURCE}"
            return _done(out=f"CONFINEMENT_FLOOR = {number}\n")
        if command[:3] == ["aws", "s3api", "get-object"]:
            assert command[command.index("--bucket") + 1] == deploy_shadow.BUCKET
            Path(command[-1]).write_bytes(_record())
            return _done(out=json.dumps({"LastModified": RAISED.isoformat()}))
        if command[:3] == ["aws", "cloudwatch", "put-metric-data"]:
            assert command[command.index("--namespace") + 1] == deploy_shadow.NAMESPACE
            metrics.append(json.loads(command[command.index("--metric-data") + 1]))
            return _done()
        raise AssertionError(command)

    job = deploy_shadow.Deploy("o/r", COMMIT, DIGEST, "1-1", run=run, clock=lambda: 0.0)
    if _writer_outcome(number) == "below":
        with pytest.raises(deploy_shadow.Refused) as refused:
            job.floor()
        assert FLOOR_COMMIT in str(refused.value)
        assert metrics == [
            [{"MetricName": "Refused", "Dimensions": [{"Name": "Reason", "Value": "below-floor"}],
              "Value": 1, "Unit": "Count"}]
        ]  # fmt: skip
    else:
        job.floor()
        assert metrics == []


def _promotion(tmp_path: Path, number: int, now: dt.datetime) -> object:
    shadow, paper = FolderStore(tmp_path / "shadow"), FolderStore(tmp_path / "paper")
    for store, n in ((shadow, 3), (paper, 2)):
        body = json.dumps({"format": 1, "floor": n, "commit": FLOOR_COMMIT}).encode()
        store.create(provision.FLOOR_KEY, body, __import__("hashlib").sha256(body).hexdigest())

    def git(args: list[str]) -> subprocess.CompletedProcess:
        assert args == ["show", f"{COMMIT}:{provision.FLOOR_SOURCE}"]
        return _done(out=f"CONFINEMENT_FLOOR = {number}\n")

    job = promote_paper.Promote(
        "o/r", "1-1", shadow, paper, None, lambda b: None, lambda r: None,
        now=lambda: now, git=git, sample_open=lambda: False, clock=lambda: 0.0,
    )  # fmt: skip
    job.commit, job.digest = COMMIT, DIGEST
    return job


@pytest.mark.parametrize(("number", "offset", "verdict"), CASES)
def test_the_promotion(number: int, offset: float | None, verdict: str, tmp_path: Path) -> None:
    """Paper's floor is 2 and shadow's 3, so the higher binds, as it does for every writer."""
    del offset, verdict
    # The folder store dates the record now, so a time before the bound is a refusal's.
    stored = dt.datetime.now(dt.UTC)
    late = stored + dt.timedelta(hours=promote_paper.FLOOR_BOUND_HOURS, seconds=1)
    job = _promotion(tmp_path, number, late)
    if _writer_outcome(number) == "below":
        with pytest.raises(Refused) as refused:
            job.floor()
        assert refused.value.reason == Reason.BELOW_FLOOR
        assert FLOOR_COMMIT in refused.value.why
    else:
        job.floor()


def test_the_promotion_waits_while_the_floor_is_fresh(tmp_path: Path) -> None:
    """Before the bound, shadow's deploy of the fix may still come, so nothing pages."""
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(hours=promote_paper.FLOOR_BOUND_HOURS - 1)
    with pytest.raises(NotYet) as waits:
        _promotion(tmp_path, 2, soon).floor()
    assert f"less than {promote_paper.FLOOR_BOUND_HOURS} hours ago" in waits.value.why


def test_the_promotion_refuses_a_floor_it_cannot_read(tmp_path: Path) -> None:
    job = _promotion(tmp_path, 3, dt.datetime.now(dt.UTC))
    job.shadow = FolderStore(tmp_path / "bare")
    with pytest.raises(Refused) as refused:
        job.floor()
    assert refused.value.reason == Reason.READ_FAILED
    assert "shadow's bucket holds no release/floor.json" in refused.value.why


# -- the pin step's judge ----------------------------------------------------------------


def test_a_layer_that_names_no_floor_holds_floor_one_and_a_bad_one_refuses() -> None:
    assert provision.layer_floor(_layer(None)) == 1
    assert provision.layer_floor(_layer(5)) == 5
    for bad in (b"floor = 0\n", b"floor = true\n", b'floor = "2"\n', b"floor = [\n"):
        with pytest.raises(ValueError):
            provision.layer_floor({"layer.toml": bad})


def test_a_release_s_layer_names_the_number_its_commit_holds() -> None:
    from ithildinruntime.runtime import units

    files = {k: v.encode() for k, v in units.release_files().items()}
    assert provision.layer_floor(files) == CONFINEMENT_FLOOR
    text = (ROOT / provision.FLOOR_SOURCE).read_text()
    assert provision.floor_in(text) == CONFINEMENT_FLOOR


@pytest.mark.parametrize(
    "floor",
    [
        None,
        b"not json",
        json.dumps({"format": 2, "floor": 3, "commit": FLOOR_COMMIT}).encode(),
        json.dumps({"format": 1, "floor": 0, "commit": FLOOR_COMMIT}).encode(),
        json.dumps({"format": 1, "floor": True, "commit": FLOOR_COMMIT}).encode(),
        json.dumps({"format": 1, "floor": 3, "commit": "main"}).encode(),
    ],
    ids=["missing", "not-json", "format", "zero", "bool", "commit"],
)
def test_a_floor_that_cannot_be_read_refuses_the_layer(floor: bytes | None) -> None:
    store = Store(DIGEST, RAISED - dt.timedelta(hours=1), floor)
    judge = provision.FloorJudge(MACHINE, store, DIGEST, "the pin")
    with pytest.raises(provision.LayerRefused) as refused:
        judge(_layer(9))
    assert "the confinement floor cannot be judged" in str(refused.value)


def test_the_plan_s_release_is_judged_by_its_pin_while_the_pin_still_names_it() -> None:
    late = RAISED + dt.timedelta(hours=1)
    # The pin still names the plan's digest and was written after the rise: refused.
    judge = provision.FloorJudge(MACHINE, Store(DIGEST, late, _record()), DIGEST, "the day's plan")
    with pytest.raises(provision.LayerRefused):
        judge(_layer(2))
    # The pin moved on since the session's start, so its first pin step judged the plan's
    # release, and a replacement VM runs it and pages rather than refusing.
    judge = provision.FloorJudge(MACHINE, Store(OTHER, late, _record()), DIGEST, "the day's plan")
    judge(_layer(2))
    assert judge.below == (_floor(), 2)


def test_a_pin_that_moved_while_the_pin_step_read_it_refuses() -> None:
    late = RAISED + dt.timedelta(hours=1)
    judge = provision.FloorJudge(MACHINE, Store(OTHER, late, _record()), DIGEST, "the pin")
    with pytest.raises(provision.LayerRefused) as refused:
        judge(_layer(5))
    assert "the pin moved while the pin step read it" in str(refused.value)


def test_the_pin_step_pages_a_session_below_the_floor_after_it_writes_the_pin(
    tmp_path: Path, monkeypatch
) -> None:
    order: list[str] = []
    monkeypatch.setattr(provision, "checked", lambda *_: (DIGEST, "the pin", "deploy"))

    def install(image, digest, counts, runner, judge=None):  # type: ignore[no-untyped-def]
        judge.below = (_floor(), 2)
        order.append("install")

    def page(digest, floor, *, number):  # type: ignore[no-untyped-def]
        assert (tmp_path / "pin" / "pin").read_text() == DIGEST + "\n"
        order.append(f"page {digest} {floor.number} {number}")

    monkeypatch.setattr(provision, "install_layer", install)
    monkeypatch.setattr(provision, "page_below_floor", page)
    (tmp_path / "pin").mkdir()
    provision.write_pin(MACHINE, None, None, tmp_path, counts={"execution": 1})  # type: ignore[arg-type]
    assert order == ["install", f"page {DIGEST} 3 2"]


# -- S3's dated read -----------------------------------------------------------------------


class Opener:
    """S3's ListObjectsV2 and a GET that honours If-Match, for one bucket."""

    def __init__(self, objects: dict[str, tuple[bytes, str, str]]) -> None:
        self.objects = objects
        self.asked: list[tuple[str, str | None]] = []
        self.rewrite: tuple[str, tuple[bytes, str, str]] | None = None

    def __call__(self, request, timeout):  # type: ignore[no-untyped-def]
        parts = urllib.parse.urlsplit(request.full_url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        match = request.get_header("If-match")
        self.asked.append((parts.path, match))
        if query.get("list-type") == "2":
            prefix = query["prefix"]
            rows = "".join(
                f"<Contents><Key>{k}</Key><LastModified>{t}</LastModified><ETag>{e}</ETag>"
                "</Contents>"
                for k, (_, t, e) in sorted(self.objects.items())
                if k.startswith(prefix)
            )
            return 200, f'<ListBucketResult xmlns="x">{rows}</ListBucketResult>'.encode()
        key = urllib.parse.unquote(parts.path[1:])
        if key not in self.objects:
            return 404, b"<Error><Code>NoSuchKey</Code></Error>"
        if self.rewrite is not None:
            name, value = self.rewrite
            self.objects[name], self.rewrite = value, None
        body, _, etag = self.objects[key]
        if match is not None and match != etag:
            return 412, b"<Error><Code>PreconditionFailed</Code></Error>"
        return 200, body


def _aws(opener: Opener) -> object:
    own = provision.Credential("AKID", "secret", "token", RAISED + dt.timedelta(hours=6))
    return provision.Aws(
        "us-east-1", own, opener=opener, clock=lambda: RAISED, pause=lambda s: None
    )


def test_a_dated_read_takes_s3_s_time_and_the_bytes_of_that_version() -> None:
    opener = Opener({
        provision.FLOOR_KEY: (_record(), "2026-12-10T21:00:00.000Z", '"e1"'),
        "release/floor.json.old": (b"x", "2026-12-01T00:00:00.000Z", '"e0"'),
    })  # fmt: skip
    body, stored = _aws(opener).dated(BUCKET, provision.FLOOR_KEY)
    assert body == _record() and stored == RAISED
    assert opener.asked[-1] == ("/release/floor.json", '"e1"')


def test_a_key_rewritten_between_the_listing_and_the_read_is_read_again() -> None:
    opener = Opener({provision.FLOOR_KEY: (_record(), "2026-12-10T21:00:00.000Z", '"e1"')})
    opener.rewrite = (provision.FLOOR_KEY, (_record(4), "2026-12-11T21:00:00.000Z", '"e2"'))
    body, stored = _aws(opener).dated(BUCKET, provision.FLOOR_KEY)
    assert body == _record(4) and stored == RAISED + dt.timedelta(days=1)


def test_a_key_s3_does_not_hold_reads_as_none() -> None:
    assert _aws(Opener({})).dated(BUCKET, provision.FLOOR_KEY) is None


# -- the page of a session below the floor -------------------------------------------------


def _host(sent: list[tuple[str, str]], status: int = 200) -> object:
    def push(unit, address, title, body, send, pause):  # type: ignore[no-untyped-def]
        return send(address, title, body) == 200

    def post(address, title, body):  # type: ignore[no-untyped-def]
        sent.append((title, body))
        return status

    return types.SimpleNamespace(
        host_settings=lambda: ("shadow", "https://ntfy.example/t"), post=post, _push=push
    )


def test_a_session_below_the_floor_pages_once_a_week_per_pin_and_floor(
    tmp_path: Path, monkeypatch
) -> None:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(provision, "_host_module", lambda: _host(sent))
    record, now = tmp_path / "floor.json", [100.0]

    def page(floor: object = None, digest: str = DIGEST) -> bool:
        return provision.page_below_floor(
            digest, floor or _floor(), number=2, record=record, clock=lambda: now[0]
        )

    assert page() and len(sent) == 1
    title, body = sent[0]
    assert title == "shadow: a session starts below the confinement floor"
    assert FLOOR_COMMIT in body and "The session runs" in body and provision.FLOOR_STEPS in body
    now[0] += provision.BELOW_FLOOR_REPEAT - 1
    assert page() and len(sent) == 1
    now[0] += 1
    assert page() and len(sent) == 2
    # A floor that rose again, or another pin, pages at once.
    assert page(_floor(4)) and len(sent) == 3
    assert page(_floor(4), OTHER) and len(sent) == 4


def test_a_page_that_fails_holds_nothing_and_never_fails_the_step(
    tmp_path: Path, monkeypatch
) -> None:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(provision, "_host_module", lambda: _host(sent, status=500))
    record = tmp_path / "floor.json"
    assert not provision.page_below_floor(DIGEST, _floor(), number=2, record=record)
    assert not record.exists()


# -- the record infra.yml writes -----------------------------------------------------------


def test_the_record_names_option_2_s_first_release_at_floor_one() -> None:
    if CONFINEMENT_FLOOR != 1:
        pytest.skip("the floor has risen, so the record names the merge that raised it")
    assert floor_script.record() == {
        "format": 1, "floor": 1, "commit": provision.FIRST_FLOOR
    }  # fmt: skip


def test_the_record_names_the_newest_commit_that_raised_the_number(monkeypatch) -> None:
    """A revert names the earlier fix's merge, not the revert's."""
    held = {"r1": 2, "r2": 3, "r3": 2}
    monkeypatch.setattr(floor_script, "number_at", lambda c, run=None: held[c])
    monkeypatch.setattr(floor_script.provision(), "floor_in", lambda text: 2)

    def run(command: list[str]) -> subprocess.CompletedProcess:
        assert command[:2] == ["git", "log"]
        return _done(out="r1\nr2\nr3\n")

    assert floor_script.record(run)["commit"] == "r1"
    held["r3"] = 3
    monkeypatch.setattr(floor_script.provision(), "floor_in", lambda text: 3)
    assert floor_script.record(run)["commit"] == "r2"


@pytest.mark.parametrize(
    ("held", "puts", "code"),
    [
        (None, 1, 0),
        ({"format": 1, "floor": CONFINEMENT_FLOOR, "commit": provision.FIRST_FLOOR}, 0, 0),
        ({"format": 1, "floor": 99, "commit": provision.FIRST_FLOOR}, 1, 0),
        ("refused", 0, 1),
    ],
    ids=["missing", "same", "other", "unreadable"],
)
def test_the_floor_is_written_only_where_the_bucket_holds_another(
    monkeypatch, held: object, puts: int, code: int
) -> None:
    monkeypatch.setattr(
        floor_script,
        "record",
        lambda run=None: {"format": 1, "floor": CONFINEMENT_FLOOR, "commit": provision.FIRST_FLOOR},
    )
    wrote: list[dict] = []

    def run(command: list[str]) -> subprocess.CompletedProcess:
        if command[2] == "get-object":
            if held is None:
                return _done(254, err="An error occurred (NoSuchKey)")
            if held == "refused":
                return _done(254, err="An error occurred (AccessDenied)")
            Path(command[-1]).write_text(json.dumps(held))
            return _done()
        assert command[2] == "put-object"
        wrote.append(json.loads(Path(command[command.index("--body") + 1]).read_text()))
        return _done()

    assert floor_script.write(BUCKET, run) == code
    assert len(wrote) == puts


# -- CI's check of a change ----------------------------------------------------------------

UNIT = {"release/systemd/ithildin-risk@.service": [["--cap-drop ALL", "--user 60105:60105"]]}
LOOSER = {"release/systemd/ithildin-risk@.service": [["--user 60105:60105"]]}


@pytest.mark.parametrize(
    ("before", "after", "numbers", "body", "passes"),
    [
        (UNIT, UNIT, (1, 1), "", True),
        (UNIT, LOOSER, (1, 1), "", False),
        (UNIT, LOOSER, (1, 2), "", True),
        (UNIT, {}, (1, 1), "", False),
        (UNIT, UNIT, (2, 1), "", False),
        (UNIT, UNIT, (2, 1), "## Why\n\nFloor moves back: reverts #900's fix.\n", True),
        (UNIT, UNIT, (2, 1), "floor moves back: lower case\n", False),
        (UNIT, UNIT, (1, 2), "", True),
        (LOOSER, UNIT, (2, 1), "", False),
        (LOOSER, UNIT, (2, 1), "Floor moves back: reverts the fix, whose container fails.\n", True),
    ],
    ids=[
        "nothing",
        "moved-not-raised",
        "moved-and-raised",
        "unit-removed",
        "lowered-unsaid",
        "lowered-said",
        "lowered-misspelled",
        "raised",
        "reverted-unsaid",
        "reverted-said",
    ],
)
def test_a_change_to_confinement_raises_the_floor(before, after, numbers, body, passes) -> None:
    passed, line = floor_script.judge_change(before, after, *numbers, body)
    assert passed is passes, line
    assert line.startswith("pass: " if passes else "::error::")


def test_the_check_reads_each_container_s_confinement_flags() -> None:
    found = floor_script.confinement(ROOT / "src")
    risk = [v for k, v in found.items() if k.endswith("ithildin-risk@.service")]
    assert len(risk) == 3
    assert risk and all("--cap-drop ALL" in run for runs in risk for run in runs)
    assert any(k.startswith("paper/") for k in found) and any(
        k.startswith("release/") for k in found
    )
    assert floor_script.unit_confinement(
        "ExecStart=/usr/bin/docker run --rm --user=1:1 \\\n  --read-only -v /a:/b img cmd\n"
    ) == [["--read-only", "--user=1:1", "-v /a:/b"]]


def test_a_commit_before_the_number_existed_holds_floor_one_after_option_2() -> None:
    def run(command: list[str]) -> subprocess.CompletedProcess:
        if command[:2] == ["git", "show"]:
            return _done(128, err="fatal: path does not exist")
        if command[:2] == ["git", "cat-file"]:
            return _done()
        assert command[:3] == ["git", "merge-base", "--is-ancestor"]
        return _done(0 if command[4] == "after" else 1)

    assert floor_script.number_at("after", run) == 1
    assert floor_script.number_at("before", run) == 0


def test_the_deploy_reports_where_the_alarm_watches() -> None:
    """deploy.tf's alarm watches the namespace and reason the deploy reports, or never fires."""
    text = (ROOT / "infra" / "modules" / "bootstrap" / "deploy.tf").read_text()
    assert f'deploy_namespace = "{deploy_shadow.NAMESPACE}"' in text
    assert f'deploy_reason    = "{deploy_shadow.FLOOR_REASON}"' in text
    assert promote_paper.Reason.BELOW_FLOOR.value == deploy_shadow.FLOOR_REASON
