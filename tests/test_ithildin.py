"""The `ithildin` tool: its account table, release check, two clears and one-line answers.

Each command runs against a store in memory, a caller named by a fixed ARN, and
a GitHub that answers from a table, so nothing here reaches AWS or GitHub. The
store suite runs the conditional delete against the folder store and the S3
emulator, and tests/test_send.py checks that a person's entries mid-decision
halt no strategy's send.
"""

from __future__ import annotations

import ast
import io
import json
import subprocess
import tarfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import ithildinruntime
from ithildinruntime.core import (
    ACCOUNTS,
    READERS,
    BlobRef,
    CapReached,
    HaltRecord,
    LossReading,
    MatchRecord,
    Mode,
    ReleaseTest,
    StopBlob,
    StoreUnavailable,
    StrategyHalt,
    SupervisorStart,
    account,
    account_halt_key,
    bundle_pin_key,
    caps_key,
    decode,
    deploy_record_key,
    drill_faults_key,
    encode,
    find_in,
    loss_stop_key,
    match_key,
    promotion_record_key,
    release_key,
    release_pin_key,
    run_cap_key,
    run_halt_key,
    run_part,
    run_stop_key,
    sha256_of,
    strategy_halt_key,
    supervisor_start_key,
)
from ithildinruntime.core.accounts import Account
from ithildinruntime.journal import (
    ClearEntry,
    HoldEntry,
    IntentEntry,
    Journal,
    PauseEntry,
    StopClearedEntry,
    StopFiredEntry,
    StopStoredEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchPullEntry,
)
from ithildinruntime.runtime import ithildin, promotion
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.ithildin import release_check
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.release_check import GhCli, Refused, Unreachable, check
from tests.support.journals import (
    AT,
    BY,
    CHAN,
    Memory,
    add,
    bring_in,
    broker_record,
    decision,
    disputed,
    fill,
    foreign,
    opening,
    outside_fill,
    planned,
    read,
    route,
    unmatched_fill,
    unmatched_order,
    unmatched_record,
    verdict,
)
from tests.support.starts import format_one

NAME = "shadow1"
SHADOW = account(NAME)
NOW = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64
OLD = "sha256:" + "b" * 64
COMMIT, OLDER, READER = "c" * 40, "d" * 40, "e" * 40
# The commit a promotion record names, apart from every deploy record's, so a check that
# compares it shows it read the promotion record.
PROMOTED = "1" * 40
PAPER = account("paper1")
HALT = "execution-book_differs-20261201T194000Z-1"
# How a line the tool prints names the caller: the ARN without its account number.
WHO = "assumed-role/owner/session"
WRITER = "f" * 32


class Hub:
    """A GitHub that answers from a table: each merged pull request, and what each commit holds.

    Every commit's files are `files`, which are this checkout's own unless a test gives others.
    """

    files = Path(__file__).parents[1]

    def __init__(self, merged: bool = True, holds: dict[str, bool] | None = None) -> None:
        self.merged = merged
        self.holds = {COMMIT: True, **(holds or {})}
        self.asked: list[str] = []

    def merge_commit(self, pull_request: int) -> str | None:
        self.asked.append(f"pull {pull_request}")
        return READER if self.merged else None

    def contains(self, commit: str, reader: str) -> bool:
        self.asked.append(f"compare {commit[:4]}")
        assert reader == READER
        return self.holds.get(commit, False)

    def tree(self, ref: str, into: Path) -> Path:
        self.asked.append(f"tree {ref[:4]}")
        return self.files


def released(store: Memory, digest: str = DIGEST, commit: str = COMMIT) -> None:
    """A store whose pin names `digest`, with its deploy record naming `commit`."""
    store.blobs[release_pin_key()] = json.dumps({"digest": digest}).encode()
    store.blobs[bundle_pin_key()] = b'{"strategies": "image"}'
    record = {"format": 1, "digest": digest, "commit": commit, "pull_request": 1, "run": 1}
    store.blobs[deploy_record_key(digest)] = json.dumps(record).encode()
    store._keys = sorted(store.blobs)


def promoted(store: Memory, digest: str = DIGEST, commit: str = PROMOTED) -> None:
    """A paper store whose pin names `digest`, with the promotion record naming `commit`.

    `runtime.promotion.promotion_record` writes the record, so it holds what the promotion
    job writes, and the store holds no deploy record, as paper's bucket holds none.
    """
    store.blobs[release_pin_key()] = json.dumps({"digest": digest}).encode()
    store.blobs[bundle_pin_key()] = b'{"strategies": "image"}'
    store._keys = sorted(store.blobs)
    assert promotion.promotion_record(store, digest, commit, "1", NOW)
    store._keys = sorted(store.blobs)


def put(store: Memory, key: str, data: bytes) -> None:
    store.blobs[key] = data
    store._keys = sorted(store.blobs)


def caps(release_needs_blob: object = False, name: str = NAME) -> bytes:
    top = {"format": 1, "account": name, "limits": {}, "release_needs_blob": release_needs_blob}
    return json.dumps(top).encode()


def halted(unstored: tuple[BlobRef, ...] = ()) -> bytes:
    """An account halt's blob, as execution's hold writes one, with its halt's record."""
    record = HaltRecord("the book and the broker differ", None, (), (), unstored)
    body = {"format": 1, "account": NAME, "halt": json.loads(encode(record))}
    return json.dumps(body).encode()


def store_with_halt(release_needs_blob: object = False) -> Memory:
    store = Memory()
    released(store)
    put(store, caps_key(NAME), caps(release_needs_blob))
    put(store, f"accounts/{NAME}/halts/{HALT}.json", b'{"halt":{"unstored":[]}}')
    journal = Journal(store, NAME, WRITER)
    journal.record(journal.view(), opening(account=NAME), NOW)
    return store


def tools(store: Memory, hub: Hub | None = None, caller=lambda: BY, now: datetime = NOW) -> Tools:
    return Tools(store, caller, hub or Hub(), lambda: now, writer=WRITER)


def run(store: Memory, *argv: str, hub: Hub | None = None, caller=lambda: BY, now: datetime = NOW):
    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(
        list(argv), tools=lambda _: tools(store, hub, caller, now), out=out, err=err
    )
    return code, out.getvalue(), err.getvalue()


def entries(store: Memory) -> list:
    return [e for _, e in Journal(store, NAME).view().persons.items()]


def kinds(store: Memory) -> list[str]:
    from ithildinruntime.journal import record_of

    return [record_of(e).__class__.__name__ for e in Journal(store, NAME).read()]


# The account table


def test_the_account_table_names_no_live_account_and_deployment_reads_it() -> None:
    assert ACCOUNTS and all(a.mode is not Mode.LIVE for a in ACCOUNTS.values())
    with pytest.raises(ValueError, match="no live account"):
        Account("live1", "live", Mode.LIVE, "live", "us-east-1", "b", ("chan_bollinger",))
    # Every row on AWS reads the table, and every account has such a row. The `ci` row runs on
    # one machine with no AWS, and its alias `ci1` has no row here, so the tool cannot reach it.
    on_aws = [p for p in ENVIRONMENTS.values() if p.machine is None]
    assert {p.deployment.account for p in on_aws} == set(ACCOUNTS)
    assert all(
        p.deployment.account not in ACCOUNTS for p in ENVIRONMENTS.values() if p.machine is not None
    )
    for place in on_aws:
        held = ACCOUNTS[place.deployment.account]
        assert (place.name, place.mode, place.bucket, place.region) == (
            held.environment,
            held.mode,
            held.bucket,
            held.region,
        )
        assert (place.deployment.name, place.deployment.strategies) == (
            held.deployment,
            held.strategies,
        )


def test_an_account_the_table_does_not_name_is_refused() -> None:
    code, out, err = run(
        Memory(), "stop", "clear", "--account", "live1", "--fired", "2", "--reason", "r"
    )
    assert code == ithildin.REFUSED and out == ""
    assert err == "ithildin: refused: the release knows no account 'live1', only paper1, shadow1\n"


# Only the tool deletes


def test_no_module_outside_the_tool_calls_the_stores_delete() -> None:
    root = Path(ithildinruntime.__file__).parent
    found = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "delete_if_match"
    }
    assert found == {
        "runtime/ithildin/clears.py",
        "runtime/ithildin/pauses.py",
        "runtime/ithildin/pins.py",
        "runtime/ithildin/switches.py",
        "runtime/ithildin/unhalts.py",
    }


# The fold reads #352's kinds, and none moves the book


def test_a_persons_kinds_are_kept_and_move_nothing() -> None:
    store = Memory()
    journal = Journal(store, NAME, WRITER)
    _, view = journal.record(journal.view(), opening(account=NAME), NOW)
    before = view.book
    made = [
        SwitchPullEntry('"p"', NOW, "a drill", BY),
        SwitchClearEntry('"p"', NOW, "the drill is done", BY),
        StrategyOffEntry("chan_bollinger", '"o"', NOW, "a fault", BY),
        StrategyOnEntry("chan_bollinger", '"o"', NOW, "mended", BY),
        ClearEntry("9", None, "a firing nothing raised", BY),
    ]
    for record in made:
        _, view = journal.record(view, record, NOW)
    assert list(view.persons.values()) == made
    assert view.book == replace(before, replayed_through=view.through.seq)
    assert list(Journal(store, NAME).view().persons) == [2, 3, 4, 5, 6]


@pytest.mark.parametrize(
    ("record", "said"),
    [
        (SwitchPullEntry("", NOW, "r", BY), "it names no tag"),
        (StrategyOffEntry("no such/one", '"o"', NOW, "r", BY), "it names no strategy"),
        (ClearEntry("9", None, "", BY), "it gives no reason"),
        (ClearEntry("9", None, "x" * 1001, BY), "more than 1000"),
        (StopClearedEntry(3, "r", "owner"), "it names no caller's ARN"),
        (StrategyOnEntry("chan_bollinger", '"o"', NOW, "r", "arn:aws:iam::12:root"), "ARN"),
    ],
)
def test_a_persons_entry_past_its_bounds_is_refused(record, said: str) -> None:
    from ithildinruntime.journal import past_bounds

    assert any(said in past for past in past_bounds(record))


# The release check


def test_the_check_passes_when_the_pin_and_each_open_run_read_the_kind() -> None:
    store, hub = Memory(), Hub(holds={OLDER: True})
    released(store)
    started = SupervisorStart(1, "shadow", "2026-12-01", "boot1", 1, OLD, NOW)
    put(store, supervisor_start_key("shadow", "2026-12-01", "boot1", 1), format_one(started))
    put(store, deploy_record_key(OLD), json.dumps({"digest": OLD, "commit": OLDER}).encode())
    check(store, SHADOW, ["clear"], hub, NOW)
    assert hub.asked == [f"pull {READERS['clear']}", "compare cccc", "compare dddd"]


def test_the_check_refuses_an_open_run_whose_release_does_not_read_the_kind() -> None:
    store = Memory()
    released(store)
    started = SupervisorStart(1, "shadow", "2026-12-01", "boot1", 1, OLD, NOW)
    put(store, supervisor_start_key("shadow", "2026-12-01", "boot1", 1), encode(started))
    put(store, deploy_record_key(OLD), json.dumps({"digest": OLD, "commit": OLDER}).encode())
    with pytest.raises(Refused, match="run 2026-12-01 runs sha256:b+ at commit dddddddddddd"):
        check(store, SHADOW, ["clear"], Hub(), NOW)


def test_the_check_reads_no_run_that_stopped_or_is_older_than_yesterday() -> None:
    store = Memory()
    released(store)
    for run, stopped in (("2026-12-01", True), ("2026-11-29", False)):
        started = SupervisorStart(1, "shadow", run, "boot1", 1, OLD, NOW)
        put(store, supervisor_start_key("shadow", run, "boot1", 1), encode(started))
        if stopped:
            put(store, run_stop_key("shadow", run), b"{}")
    check(store, SHADOW, ["clear"], Hub(), NOW)


CURE = "Tell the owner, and write no record by hand, because the VM's start check would accept it"
PROMOTION = f"release/promotions/{DIGEST}.json"
DEPLOY = deploy_record_key(DIGEST)
NO_COMMIT = f"the promotion record of the pin at {PROMOTION} names no commit. {CURE}"
OTHER_DIGEST = (
    f"the promotion record of the pin at {PROMOTION} names another digest or none. {CURE}"
)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda s: s.blobs.pop(release_pin_key()), "the pin at release/pin.json is not stored"),
        (
            lambda s: s.blobs.pop(deploy_record_key(DIGEST)),
            "neither a deploy record nor a promotion record of the pin is stored, at "
            f"{DEPLOY} or {PROMOTION}. {CURE}",
        ),
        (
            lambda s: s.blobs.update({release_pin_key(): b'{"digest":"x"}'}),
            "release/pin.json names no digest",
        ),
    ],
)
def test_the_check_refuses_a_pin_or_record_it_cannot_follow(change, said: str) -> None:
    store = Memory()
    released(store)
    change(store)
    store._keys = sorted(store.blobs)
    with pytest.raises(Refused) as refused:
        check(store, SHADOW, ["clear"], Hub(), NOW)
    assert str(refused.value) == said


def test_on_paper_the_check_compares_the_commit_each_promotion_record_names() -> None:
    store, hub = Memory(), Hub(holds={PROMOTED: True, OLDER: True})
    promoted(store)
    started = SupervisorStart(1, "paper", "2026-12-01", "boot1", 1, OLD, NOW)
    put(store, supervisor_start_key("paper", "2026-12-01", "boot1", 1), encode(started))
    promoted_old = {"format": 1, "digest": OLD, "commit": OLDER}
    put(store, promotion_record_key(OLD), json.dumps(promoted_old).encode())
    assert not [k for k in store.blobs if k.startswith("release/deploys/")]
    check(store, PAPER, ["clear"], hub, NOW)
    assert hub.asked == [f"pull {READERS['clear']}", "compare 1111", "compare dddd"]


def test_on_paper_the_check_refuses_a_release_its_promotion_record_says_does_not_read() -> None:
    store = Memory()
    promoted(store)
    with pytest.raises(Refused) as refused:
        check(store, PAPER, ["clear"], Hub(holds={PROMOTED: False}), NOW)
    assert str(refused.value) == (
        f"the pin runs {DIGEST} at commit 111111111111, which does not read clear, first read by "
        f"pull request #{READERS['clear']}. Wait until every session runs a release that reads it"
    )


def test_a_deploy_record_is_read_before_a_promotion_record_as_the_vms_start_check_does() -> None:
    store, hub = Memory(), Hub(holds={PROMOTED: False})
    released(store)
    promoted_too = {"digest": DIGEST, "commit": PROMOTED}
    put(store, promotion_record_key(DIGEST), json.dumps(promoted_too).encode())
    check(store, SHADOW, ["clear"], hub, NOW)
    assert hub.asked == [f"pull {READERS['clear']}", "compare cccc"]


def test_on_shadow_a_promotion_record_admits_a_release_as_the_vms_start_check_does() -> None:
    store, hub = Memory(), Hub(holds={PROMOTED: True})
    promoted(store)
    check(store, SHADOW, ["clear"], hub, NOW)
    assert hub.asked == [f"pull {READERS['clear']}", "compare 1111"]


@pytest.mark.parametrize(
    ("record", "said"),
    [
        (
            None,
            "neither a deploy record nor a promotion record of the pin is stored, at "
            f"release/deploys/{DIGEST}.json or {PROMOTION}. {CURE}",
        ),
        ({"format": 1, "digest": DIGEST}, NO_COMMIT),
        ({"digest": DIGEST, "commit": "c" * 39}, NO_COMMIT),
        ({"digest": DIGEST, "commit": PROMOTED + "/x"}, NO_COMMIT),
        ({"digest": DIGEST, "commit": None}, NO_COMMIT),
        ({"digest": DIGEST, "commit": int(PROMOTED)}, NO_COMMIT),
        ({"digest": OLD, "commit": PROMOTED}, OTHER_DIGEST),
        ({"commit": PROMOTED}, OTHER_DIGEST),
        (
            [PROMOTED],
            f"the promotion record of the pin at {PROMOTION} is not a JSON object. {CURE}",
        ),
    ],
)
def test_on_paper_a_promotion_record_missing_or_naming_no_commit_refuses(record, said) -> None:
    store = Memory()
    promoted(store)
    if record is None:
        store.blobs.pop(promotion_record_key(DIGEST))
    else:
        store.blobs[promotion_record_key(DIGEST)] = json.dumps(record).encode()
    store._keys = sorted(store.blobs)
    hub = Hub()
    with pytest.raises(Refused) as refused:
        check(store, PAPER, ["clear"], hub, NOW)
    assert str(refused.value) == said
    assert hub.asked == []


def test_a_deploy_record_naming_no_commit_refuses_beside_a_good_promotion_record() -> None:
    store = Memory()
    promoted(store)
    put(store, deploy_record_key(DIGEST), json.dumps({"digest": DIGEST}).encode())
    with pytest.raises(Refused) as refused:
        check(store, PAPER, ["clear"], Hub(), NOW)
    assert str(refused.value) == f"the deploy record of the pin at {DEPLOY} names no commit. {CURE}"


@pytest.mark.parametrize(
    ("record", "wrong"),
    [
        ({"digest": OLD, "commit": COMMIT}, "names another digest or none"),
        ([COMMIT], "is not a JSON object"),
    ],
)
def test_a_wrong_deploy_record_refuses_beside_a_good_promotion_record(
    record: object, wrong: str
) -> None:
    store = Memory()
    promoted(store)
    put(store, deploy_record_key(DIGEST), json.dumps(record).encode())
    with pytest.raises(Refused) as refused:
        check(store, PAPER, ["clear"], Hub(), NOW)
    assert str(refused.value) == f"the deploy record of the pin at {DEPLOY} {wrong}. {CURE}"


def test_the_pins_own_refusal_names_no_record_cure() -> None:
    store = Memory()
    promoted(store)
    put(store, release_pin_key(), b"[1]")
    with pytest.raises(Refused) as refused:
        check(store, PAPER, ["clear"], Hub(), NOW)
    assert str(refused.value) == f"the pin at {release_pin_key()} is not a JSON object"


@pytest.mark.parametrize(
    ("key", "what"),
    [(deploy_record_key(DIGEST), "deploy"), (promotion_record_key(DIGEST), "promotion")],
)
def test_a_record_the_store_does_not_answer_for_stops_the_check(key: str, what: str) -> None:
    store, hub = Memory(), Hub(holds={PROMOTED: True})
    promoted(store)
    kept = store.get

    def get(asked: str) -> bytes:
        if asked == key:
            raise StoreUnavailable(asked, "503 SlowDown")
        return kept(asked)

    store.get = get  # type: ignore[method-assign]
    with pytest.raises(Unreachable) as unreached:
        check(store, PAPER, ["clear"], hub, NOW)
    assert str(unreached.value) == (
        f"the {what} record of the pin at {key} could not be read: 503 SlowDown"
    )
    assert hub.asked == []


def test_an_open_runs_release_with_no_record_refuses_and_names_the_run() -> None:
    store = Memory()
    promoted(store)
    started = SupervisorStart(1, "paper", "2026-12-01", "boot1", 1, OLD, NOW)
    put(store, supervisor_start_key("paper", "2026-12-01", "boot1", 1), encode(started))
    with pytest.raises(Refused) as refused:
        check(store, PAPER, ["clear"], Hub(holds={PROMOTED: True}), NOW)
    assert str(refused.value) == (
        "neither a deploy record nor a promotion record of run 2026-12-01 is stored, at "
        f"{deploy_record_key(OLD)} or {promotion_record_key(OLD)}. {CURE}"
    )


def test_the_check_refuses_a_reader_that_has_not_merged() -> None:
    store = Memory()
    released(store)
    with pytest.raises(Refused, match="has not merged, so no release reads it yet"):
        check(store, SHADOW, ["clear"], Hub(merged=False), NOW)


def test_the_check_refuses_a_kind_no_pull_request_is_named_for() -> None:
    store = Memory()
    released(store)
    with pytest.raises(Refused, match="no merged pull request is named"):
        check(store, SHADOW, ["a_newer_kind"], Hub(), NOW)


def test_gh_is_asked_for_the_merge_commit_and_the_compare() -> None:
    asked: list[list[str]] = []
    answers = {
        "pulls": {"merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": READER},
        "compare": {"status": "behind"},
    }

    def gh(command, **_):
        asked.append(command)
        found = answers["pulls" if "/pulls/" in command[2] else "compare"]
        return subprocess.CompletedProcess(command, 0, json.dumps(found), "")

    hub = GhCli(run=gh)
    assert hub.merge_commit(7) == READER
    assert hub.contains(COMMIT, READER) is False
    assert asked == [
        ["gh", "api", "repos/l3a0/ithildin-runtime/pulls/7"],
        ["gh", "api", f"repos/l3a0/ithildin-runtime/compare/{READER}...{COMMIT}"],
    ]
    answers["compare"] = {"status": "ahead"}
    assert hub.contains(COMMIT, READER) is True
    answers["pulls"] = {"merged_at": None, "merge_commit_sha": READER}
    assert hub.merge_commit(7) is None


def _archive(*files: str, link: str | None = None) -> bytes:
    made = io.BytesIO()
    with tarfile.open(fileobj=made, mode="w:gz") as archive:
        for name in files:
            member = tarfile.TarInfo(name)
            member.size = 2
            archive.addfile(member, io.BytesIO(b"a\n"))
        if link is not None:
            member = tarfile.TarInfo("one/link")
            member.type, member.linkname = tarfile.SYMTYPE, link
            archive.addfile(member)
    return made.getvalue()


def test_an_archive_whose_link_leads_nowhere_is_told_without_its_folders_name(tmp_path) -> None:
    """GitHub names that folder after the repository, which may be one no line names."""
    made = io.BytesIO()
    with tarfile.open(fileobj=made, mode="w:gz") as archive:
        member = tarfile.TarInfo("someone-kept-abc/link")
        member.type, member.linkname = tarfile.LNKTYPE, "someone-kept-abc/gone"
        archive.addfile(member)

    def gh(command, **given):
        return subprocess.CompletedProcess(command, 0, made.getvalue(), b"")

    with pytest.raises(Unreachable, match="could not be unpacked") as raised:
        GhCli(run=gh).tree("main", tmp_path)
    assert "someone" not in str(raised.value)


def test_gh_hands_out_the_files_of_one_commit(tmp_path) -> None:
    asked: list[list[str]] = []

    def gh(command, **given):
        asked.append(command)
        assert "text" not in given
        return subprocess.CompletedProcess(command, 0, _archive("repo-c/src/a.py"), b"")

    root = GhCli(run=gh).tree(COMMIT, tmp_path)
    assert root == tmp_path / "repo-c" and (root / "src/a.py").read_bytes() == b"a\n"
    GhCli(run=gh).tree("main", tmp_path / "two")
    # A tag named main would answer the branch's short name.
    assert asked == [
        ["gh", "api", f"repos/l3a0/ithildin-runtime/tarball/{COMMIT}"],
        ["gh", "api", "repos/l3a0/ithildin-runtime/tarball/refs/heads/main"],
    ]


@pytest.mark.parametrize(
    ("code", "data"),
    [
        (1, b""),
        (0, b"no archive"),
        (0, b""),
        (0, _archive("one/a", "two/a")),
        (0, _archive("../outside")),
        (0, _archive()),
        (0, _archive("one/a", link="../../outside")),
    ],
    ids=["refused", "no archive", "empty", "two folders", "a file outside", "no file", "a link"],
)
def test_an_archive_that_cannot_be_used_is_unreachable(code: int, data: bytes, tmp_path) -> None:
    into = tmp_path / "into"
    into.mkdir()
    hub = GhCli(run=lambda command, **_: subprocess.CompletedProcess(command, code, data, b""))
    with pytest.raises(Unreachable, match="archive of the repository at main"):
        hub.tree("main", into)
    assert [one.name for one in tmp_path.iterdir()] == ["into"]


@pytest.mark.parametrize("bound", ["_PACKED", "_UNPACKED"])
def test_an_archive_past_a_bound_is_refused_before_a_file_is_written(
    bound: str, monkeypatch, tmp_path
) -> None:
    data = _archive("one/a", "one/b")
    size = {"_PACKED": len(data), "_UNPACKED": 4}[bound]
    hub = GhCli(run=lambda command, **_: subprocess.CompletedProcess(command, 0, data, b""))
    monkeypatch.setattr(release_check, bound, size - 1)
    with pytest.raises(Unreachable, match="archive of the repository at main"):
        hub.tree("main", tmp_path)
    assert not any(tmp_path.iterdir())
    monkeypatch.setattr(release_check, bound, size)
    assert (hub.tree("main", tmp_path) / "b").is_file()


@pytest.mark.parametrize("ref", ["", "mainly", "main/../x", COMMIT[:-1], f"{COMMIT}/x"])
def test_only_main_or_a_whole_commit_is_fetched(ref: str, tmp_path) -> None:
    def never(*_: object, **__: object) -> None:
        raise AssertionError("gh ran")

    with pytest.raises(Refused, match="neither main nor a commit"):
        GhCli(run=never).tree(ref, tmp_path)


def test_gh_that_cannot_answer_is_unreachable() -> None:
    def failing(command, **_):
        return subprocess.CompletedProcess(command, 1, "", "HTTP 401")

    with pytest.raises(Unreachable, match="gh auth login"):
        GhCli(run=failing).merge_commit(7)

    def missing(command, **_):
        raise FileNotFoundError("gh")

    with pytest.raises(Unreachable, match="could not run"):
        GhCli(run=missing).merge_commit(7)


# halt clear


def test_a_halt_clear_journals_who_cleared_it_and_why_and_releases_it() -> None:
    store = store_with_halt()
    code, out, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert (code, err) == (ithildin.DONE, "")
    assert out.splitlines() == [
        f"entry 2 journals the clear of {HALT}, by {WHO}",
        "the release test releases it",
    ]
    assert entries(store) == [ClearEntry(HALT, None, "looked", BY)]


def _cap(run: str, component: str = "alpha") -> tuple[str, bytes]:
    record = CapReached(
        1, "shadow", run, component, 4, 3, 1, 2, f"ithildin-{component}@1.service ended", NOW
    )
    return run_cap_key("shadow", run, component), encode(record)


def test_a_halt_clear_refuses_while_the_newest_run_holds_a_restart_caps_record() -> None:
    store = store_with_halt()
    put(store, *_cap("2026-11-30", "risk"))
    put(store, *_cap("2026-12-01"))
    code, out, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert (code, out) == (ithildin.REFUSED, "")
    assert "run 2026-12-01 holds the restart cap's record of alpha, after 4 restarts" in err
    assert "ithildin-alpha@1.service ended" in err and "risk" not in err
    assert "next morning's start" in err
    assert entries(store) == []


def test_a_halt_clear_goes_ahead_once_a_newer_run_holds_no_restart_caps_record() -> None:
    store = store_with_halt()
    put(store, *_cap("2026-11-30"))
    put(store, run_halt_key("shadow", "2026-12-01"), b"{}")
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert (code, err) == (ithildin.DONE, "")
    assert entries(store) == [ClearEntry(HALT, None, "looked", BY)]


def test_a_halt_clear_refuses_and_names_a_restart_caps_record_it_cannot_read() -> None:
    store = store_with_halt()
    key = run_cap_key("shadow", "2026-12-01", "alpha")
    put(store, key, b"not a record")
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert code == ithildin.REFUSED
    assert f"{key}, which cannot be read" in err
    assert entries(store) == []


def test_a_halt_clear_waits_when_the_runs_cannot_be_listed() -> None:
    store = store_with_halt()
    put(store, *_cap("2026-12-01"))
    real = store.list
    failed: list[str] = []

    def listing(prefix: str, after: str | None) -> list[str]:
        # Only the clear's first read of recent runs fails, so the release check's own read,
        # which comes after it, cannot be what refuses.
        if prefix == "runs/shadow/" and after is not None and not failed:
            failed.append(prefix)
            raise StoreUnavailable(prefix, "503: no answer")
        return real(prefix, after)

    store.list = listing  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert code == ithildin.UNREACHABLE and "could not be listed" in err
    assert entries(store) == []


def test_yesterdays_restart_caps_record_still_refuses_the_morning_after() -> None:
    store = store_with_halt()
    put(store, *_cap("2026-11-30"))
    code, _, err = run(
        store,
        "halt",
        "clear",
        "--account",
        NAME,
        HALT,
        "--reason",
        "looked",
        now=datetime(2026, 12, 1, 1, 0, tzinfo=UTC),
    )
    assert code == ithildin.REFUSED and "run 2026-11-30 holds" in err
    assert entries(store) == []


def test_a_key_written_ahead_for_a_later_run_hides_no_record_of_today() -> None:
    store = store_with_halt()
    put(store, *_cap("2026-12-01"))
    put(store, drill_faults_key("shadow", "2026-12-02"), b"{}")
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert code == ithildin.REFUSED and "run 2026-12-01 holds" in err
    assert entries(store) == []


def test_a_second_halt_clear_names_the_entry_that_did_it() -> None:
    store = store_with_halt()
    run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    code, out, _ = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "again")
    assert code == ithildin.DONE
    assert out == f"nothing to do: {HALT} is released, by entry 2, a clear by {WHO}\n"
    assert len(entries(store)) == 1


def test_a_halt_clear_writes_the_release_blob_first_where_the_caps_ask_for_it() -> None:
    store = store_with_halt(release_needs_blob=True)
    code, out, _ = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    data = json.dumps({"account": NAME, "firing": HALT}, sort_keys=True, separators=(",", ":"))
    sha = sha256_of(data.encode())
    assert code == ithildin.DONE
    assert store.blobs[release_key(NAME, sha)] == data.encode()
    assert out.splitlines()[0] == f"stored the release blob {release_key(NAME, sha)}"
    assert out.splitlines()[-1] == "the release test releases it"
    assert entries(store) == [ClearEntry(HALT, sha, "looked", BY)]


def test_a_rerun_after_the_release_blob_finds_it_and_journals_once() -> None:
    store = store_with_halt(release_needs_blob=True)
    data = json.dumps({"account": NAME, "firing": HALT}, sort_keys=True, separators=(",", ":"))
    put(store, release_key(NAME, sha256_of(data.encode())), data.encode())
    code, out, _ = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert code == ithildin.DONE and "stored the release blob" not in out
    assert len(entries(store)) == 1


HOLD = "supervisor-unclean_stop-20261201T143000Z-1"
# When the hold's blob says it was written, which its key's time, 14:30, is not.
WRITTEN = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def _held(
    store: Memory,
    *,
    pauses: tuple[tuple[str, str], ...] = (("chan_bollinger", "2026-11-30"),),
    through: int | None = None,
    ran_at: datetime = NOW,
    blob: bool = True,
) -> str:
    """A hold of chan_bollinger written at `WRITTEN` for the run of 2026-11-30, a pause naming
    each strategy and run of `pauses`, and a match record at `through` that ran at `ran_at`."""
    at = datetime(2026, 12, 1, 14, 30, tzinfo=UTC)
    hold = StrategyHalt(1, NAME, "chan_bollinger", "unclean_stop", "unclean", "2026-11-30", WRITTEN)
    put(
        store,
        strategy_halt_key(NAME, "chan_bollinger", "supervisor", "unclean_stop", at, 1),
        encode(hold) if blob else b"{}",
    )
    journal = Journal(store, NAME, WRITER)
    for strategy, stopped in pauses:
        pause = PauseEntry(SHADOW.deployment, stopped, None, (strategy,), "unclean", (), True)
        journal.record(journal.view(), pause, NOW)
    if through is not None:
        run = run_part(SHADOW.mode, NOW.date(), NOW.date())
        made = MatchRecord(1, SHADOW.deployment, run, through, 0, 0, "nothing", ran_at)
        put(store, match_key(SHADOW.deployment, run, ran_at), encode(made))
    return f"chan_bollinger/{HOLD}"


def test_a_strategy_halts_clear_names_its_strategy() -> None:
    store = store_with_halt()
    firing = _held(store, through=2)
    code, _, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "confirmed")
    assert (code, err) == (ithildin.DONE, "")
    assert entries(store) == [ClearEntry(firing, None, "confirmed", BY)]


def test_a_retired_strategys_halt_is_refused_and_nothing_is_written() -> None:
    store = store_with_halt()
    _held(store, through=2)
    key = strategy_halt_key(NAME, "chan_bollinger", "supervisor", "retired", WRITTEN, 1)
    halt = StrategyHalt(1, NAME, "chan_bollinger", "retired", "lost", "2026-11-30", WRITTEN)
    put(store, key, encode(halt))
    before = dict(store.blobs)
    firing = "chan_bollinger/supervisor-retired-20261201T150000Z-1"
    code, out, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "why not")
    assert code == ithildin.REFUSED and out == ""
    assert "chan_bollinger is retired" in err and "newer registration" in err
    assert store.blobs == before


def test_a_retired_halt_the_supervisor_cleared_takes_the_owners_release() -> None:
    """The supervisor's clear names no release blob, and on such an account it releases nothing."""
    store = store_with_halt(release_needs_blob=True)
    key = strategy_halt_key(NAME, "chan_bollinger", "supervisor", "retired", WRITTEN, 1)
    halt = StrategyHalt(1, NAME, "chan_bollinger", "retired", "lost", "2026-11-30", WRITTEN)
    put(store, key, encode(halt))
    firing = "chan_bollinger/supervisor-retired-20261201T150000Z-1"
    add(Journal(store, NAME, WRITER), ClearEntry(firing, None, "a newer sample opened", BY))
    code, _, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "read it")
    assert (code, err) == (ithildin.DONE, "")
    test = ReleaseTest(find_in(store.get), NAME, Journal(store, NAME).view().clears)
    assert test.released(firing)


def test_a_hold_no_pause_names_clears_once_a_match_has_run_since_it_was_written() -> None:
    store = store_with_halt()
    # A record at exactly the time the hold was written counts.
    firing = _held(store, pauses=(), through=0, ran_at=WRITTEN)
    code, _, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "ok")
    assert (code, err) == (ithildin.DONE, "")


def test_a_pause_of_another_run_or_strategy_does_not_hold_the_clear_back() -> None:
    # The record judged only through entry 1, before both pauses, and still the clear passes,
    # since neither pause is this hold's.
    store = store_with_halt()
    pauses = (("chan_bollinger", "2026-11-20"), ("other", "2026-11-30"))
    firing = _held(store, pauses=pauses, through=1)
    code, _, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "ok")
    assert (code, err) == (ithildin.DONE, "")


def test_a_decision_made_after_the_hold_does_not_hold_the_clear_back() -> None:
    store = store_with_halt()
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    add(journal, decision(at=WRITTEN + timedelta(minutes=30)))
    firing = _held(store, pauses=(), through=0)
    code, _, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "ok")
    assert (code, err) == (ithildin.DONE, "")


@pytest.mark.parametrize(("after", "done"), [(timedelta(0), False), (timedelta(seconds=1), True)])
def test_a_decision_at_the_holds_own_time_holds_the_clear_back(
    after: timedelta, done: bool
) -> None:
    store = store_with_halt()
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    add(journal, decision(at=WRITTEN + after))
    firing = _held(store, pauses=(), through=0)
    code, _, _ = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "ok")
    assert code == (ithildin.DONE if done else ithildin.REFUSED)


@pytest.mark.parametrize(
    ("failing", "answer", "code", "said"),
    [
        # The first read, of the captures the blob names, and the clear's own second read.
        (1, "503: no answer", ithildin.UNREACHABLE, "could not be read"),
        (2, "503: no answer", ithildin.UNREACHABLE, "blob could not be read"),
        (2, "403 AccessDenied", ithildin.REFUSED, "blob could not be read: the store refused"),
    ],
)
def test_a_store_fault_on_the_holds_blob_never_clears_it(
    failing: int, answer: str, code: int, said: str
) -> None:
    store = store_with_halt()
    firing = _held(store, pauses=(), through=0)
    held = strategy_halt_key(
        NAME,
        "chan_bollinger",
        "supervisor",
        "unclean_stop",
        datetime(2026, 12, 1, 14, 30, tzinfo=UTC),
        1,
    )
    real = store.get
    reads: list[str] = []

    def get(key: str) -> bytes:
        reads.append(key)
        if key == held and reads.count(held) == failing:
            raise StoreUnavailable(key, answer)
        return real(key)

    store.get = get  # type: ignore[method-assign]
    got, _, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "ok")
    assert got == code and said in err, err
    assert "may write the journal" not in err
    assert entries(store) == []


BEFORE = WRITTEN - timedelta(minutes=1)


def test_a_hold_waits_for_the_match_to_judge_every_decision_made_before_it() -> None:
    # A decision at 14:00 precedes the hold written at 15:00, and no pause names the hold.
    store = store_with_halt()
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    decided = add(journal, decision(at=datetime(2026, 12, 1, 14, 0, tzinfo=UTC)))
    firing = _held(store, pauses=(), through=decided - 1)
    code, _, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "early")
    assert code == ithildin.REFUSED and f"judged through entry {decided}" in err


@pytest.mark.parametrize(
    ("held", "said"),
    [
        ({"blob": False, "through": 9}, "is no strategy's halt this release reads"),
        ({"pauses": ()}, "has stored no record"),
        # A record from after the key's time and before the hold was written does not count.
        ({"pauses": (), "through": 9, "ran_at": BEFORE}, "when the hold was written"),
        (
            {"pauses": (), "through": 9, "ran_at": WRITTEN - timedelta(seconds=1)},
            "when the hold was written",
        ),
        ({"through": 1}, "the hold's pause at entry 2"),
        # The refusal names a day order's send result not stored among what holds the match.
        ({"through": 1}, "a day order whose decision has an acknowledged order and no stored send"),
        # With two pauses of the hold's run, the newer decides.
        (
            {"pauses": (("chan_bollinger", "2026-11-30"),) * 2, "through": 2},
            "the hold's pause at entry 3",
        ),
    ],
)
def test_a_holds_clear_waits_for_a_match_run_past_it(held: dict, said: str) -> None:
    store = store_with_halt()
    firing = _held(store, **held)
    before = dict(store.blobs)
    code, out, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "early")
    assert code == ithildin.REFUSED and out == ""
    assert said in err, err
    assert store.blobs == before


def test_an_unmatched_entrys_clear_counts_from_after_it() -> None:
    store = store_with_halt()
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    add(journal, unmatched_record(broker_record("r1", "5000"), read=2))
    code, out, _ = run(store, "halt", "clear", "--account", NAME, "3", "--reason", "a deposit")
    assert code == ithildin.DONE
    assert out.splitlines()[-1] == "the release test releases it"


@pytest.mark.parametrize("stored", [True, False])
def test_no_clear_ends_an_outside_fill_or_a_fill_it_brought_in(stored: bool) -> None:
    """Only the owner's blob does, so the command says so and journals nothing."""
    store = store_with_halt()
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    seq = bring_in(journal, fill("x::1", "x-1", 1), account=NAME, stored=stored)
    before = dict(store.blobs)
    why = "so there is nothing to clear" if stored else "is not stored. No clear ends that"
    for number, said in (
        (seq, f"entry {seq} is an outside_fill"),
        (seq - 2, f"entry {seq}, an outside_fill, brought the fill at entry {seq - 2} into"),
    ):
        code, out, err = run(
            store, "halt", "clear", "--account", NAME, str(number), "--reason", "looked at"
        )
        assert code == ithildin.REFUSED and out == ""
        assert err.startswith(f"ithildin: refused: {said}") and err.rstrip().endswith(why)
    assert store.blobs == before


@pytest.mark.parametrize(
    ("made", "moves"),
    [
        (unmatched_fill(fill("x::1", "x-1", 1)), True),
        (unmatched_fill(fill("x::1", "x-1", 0)), False),
        (unmatched_order(foreign("x-1", 1)), False),
    ],
    ids=["a fill", "for zero shares", "an order"],
)
def test_a_clear_of_an_unmatched_fill_says_it_moves_no_book(made: object, moves: bool) -> None:
    store = store_with_halt()
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    kept = add(journal, made)
    # Another entry that keeps a fill says nothing of this one.
    add(journal, unmatched_fill(fill("x::9", "x-9", 1)))
    code, out, err = run(store, "halt", "clear", "--account", NAME, str(kept), "--reason", "r")
    assert code == ithildin.DONE, err
    assert ("a clear moves no book" in out) is moves
    assert (f"`ithildin fill confirm --account {NAME} --entries {kept} " in out) is moves


def _disputed_store(release_needs_blob: object = False) -> tuple[Memory, int]:
    store = store_with_halt(release_needs_blob)
    journal = Journal(store, NAME, WRITER)
    order = planned(1, 4)
    for made in (read(), decision(order), *route("PartlyFilled", order, decided=3)):
        add(journal, made)
    return store, add(journal, disputed(fill("b1-f1", "b1", 3)))


def test_a_clear_ends_a_fill_in_dispute_and_says_the_book_keeps_the_first_content() -> None:
    store, seq = _disputed_store()
    command = ("halt", "clear", "--account", NAME, str(seq), "--reason", "looked at the statement")
    code, out, err = run(store, *command)
    assert (code, err) == (ithildin.DONE, "")
    assert out.splitlines() == [
        f"entry {seq + 1} journals the clear of {seq}, by {WHO}",
        "the release test releases it",
        # Written out, since a person acts on it.
        "a clear moves no book, which keeps the content first applied. Where the broker's position "
        "or cash follows the other content, the next recover still halts on the difference, until "
        "`ithildin override`, which #11 builds, corrects the book. A clear made by mistake may "
        "not be caught where the two contents differ only in time or order",
    ]
    assert entries(store)[-1] == ClearEntry(str(seq), None, "looked at the statement", BY)
    _ = Journal(store, NAME).view().book
    # A second clear finds it released and journals nothing.
    before = dict(store.blobs)
    code, out, _ = run(store, *command)
    assert code == ithildin.DONE and out.startswith(f"nothing to do: {seq} is released, by entry ")
    assert store.blobs == before
    # A clear of another halt says nothing of the dispute.
    code, out, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "ended")
    assert (code, err) == (ithildin.DONE, "")
    assert "content" not in out


def test_a_clear_of_a_fill_in_dispute_writes_the_owners_blob_where_the_caps_ask_for_it() -> None:
    store, seq = _disputed_store(release_needs_blob=True)
    code, out, err = run(store, "halt", "clear", "--account", NAME, str(seq), "--reason", "looked")
    data = json.dumps({"account": NAME, "firing": str(seq)}, sort_keys=True, separators=(",", ":"))
    assert (code, err) == (ithildin.DONE, "")
    assert store.blobs[release_key(NAME, sha256_of(data.encode()))] == data.encode()
    assert "the release test releases it" in out.splitlines()
    _ = Journal(store, NAME).view().book


def test_a_clear_before_an_outside_fill_does_not_read_as_the_fill_released() -> None:
    """The fill was cleared first, and the account still holds until the owner's blob is read."""
    store = store_with_halt()
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    kept = add(journal, unmatched_fill(fill("x::1", "x-1", 1)))
    add(journal, ClearEntry(str(kept), None, "looked at", BY))
    switched = add(journal, StrategyOffEntry(CHAN, '"off-1"', AT, "a trade", BY))
    add(journal, outside_fill(kept, off=switched, account=NAME))
    code, out, err = run(store, "halt", "clear", "--account", NAME, str(kept), "--reason", "again")
    assert code == ithildin.REFUSED and out == ""
    assert "is not stored. No clear ends that" in err


@pytest.mark.parametrize(
    "firing",
    [
        "execution-book_differs-20261201T194000Z-2",
        "chan_bollinger/supervisor-unclean_stop-20261201T194000Z-1",
        "7",
    ],
)
def test_a_firing_no_list_shows_is_refused_and_nothing_is_written(firing: str) -> None:
    store = store_with_halt()
    before = dict(store.blobs)
    code, out, err = run(store, "halt", "clear", "--account", NAME, firing, "--reason", "early")
    assert code == ithildin.REFUSED and out == ""
    assert err.startswith(f"ithildin: refused: no list of {NAME}'s open firings shows {firing}")
    assert store.blobs == before


def test_no_halts_id_is_refused() -> None:
    code, _, err = run(Memory(), "halt", "clear", "--account", NAME, "my halt", "--reason", "x")
    assert code == ithildin.REFUSED and "'my halt' is no halt's id" in err


def test_missing_caps_refuse_the_clear_and_name_the_setup_step() -> None:
    store = store_with_halt()
    del store.blobs[caps_key(NAME)]
    store._keys = sorted(store.blobs)
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "looked")
    assert code == ithildin.REFUSED
    assert "caps.json is missing, so the release test can release nothing" in err
    assert "step 7 of `### Set up the shadow environment`" in err
    assert entries(store) == []


def test_a_halt_over_a_capture_not_yet_stored_is_refused_until_it_is() -> None:
    store = store_with_halt()
    capture = BlobRef("runs/shadow/2026-12-01/20261201T194000Z/data/snapshot.json", "1" * 64)
    put(store, f"accounts/{NAME}/halts/{HALT}.json", halted((capture,)))
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "early")
    assert code == ithildin.REFUSED
    assert f"names a capture not yet stored at {capture.key}" in err
    put(store, capture.key, b"other bytes")
    assert run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")[0] == 1
    store.head = lambda key, head=store.head: (  # type: ignore[method-assign]
        replace(head(key), ref=capture) if key == capture.key else head(key)
    )
    assert run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "stored")[0] == 0


def test_a_result_key_names_the_hold_its_fault_wrote() -> None:
    store = store_with_halt()
    at = datetime(2026, 12, 1, 19, 40, tzinfo=UTC)
    held = account_halt_key(NAME, "execution", "quote_fault", at, 1)
    put(store, held, b"{}")
    given = "shadow/2026-12-01/20261201T194000Z/execution-send"
    code, _, err = run(store, "halt", "clear", "--account", NAME, given, "--reason", "x")
    assert code == ithildin.REFUSED
    assert "execution-quote_fault-20261201T194000Z-1" in err
    assert "--account shadow1 execution-quote_fault-20261201T194000Z-1 --reason <why>" in err
    other = "shadow/2026-12-01/20261202T194000Z/risk"
    code, out, _ = run(store, "halt", "clear", "--account", NAME, other, "--reason", "x")
    assert code == ithildin.DONE and "whose halt ended with its decision" in out
    assert entries(store) == []


def test_a_release_check_that_refuses_leaves_nothing_written() -> None:
    store = store_with_halt(release_needs_blob=True)
    before = dict(store.blobs)
    hub = Hub(holds={COMMIT: False})
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x", hub=hub)
    assert code == ithildin.REFUSED and "does not read clear" in err
    assert store.blobs == before


def test_another_writers_clear_of_the_same_firing_is_found_and_not_written_twice() -> None:
    store = store_with_halt()
    create = store.create

    def racing(key: str, data: bytes, sha256: str) -> str:
        if key.startswith(f"journal/{NAME}/") and not store.blobs.get("raced"):
            store.blobs["raced"] = b"1"
            other = Journal(store, NAME, "a" * 32)
            other.record(other.view(), ClearEntry(HALT, None, "theirs", BY), NOW)
        return create(key, data, sha256)

    store.create = racing  # type: ignore[method-assign]
    code, out, _ = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "mine")
    assert code == ithildin.DONE
    assert out == f"nothing more to do: entry 2 already clears it, by {WHO}\n"
    assert entries(store) == [ClearEntry(HALT, None, "theirs", BY)]


# stop clear


def fired(
    store: Memory, stored: bool = True, blob: bool = True, name: str = NAME
) -> tuple[Journal, int]:
    """A firing of the loss stop, with its blob and its `stop_stored` where asked."""
    journal = Journal(store, name, WRITER)
    _, view = journal.record(journal.view(), opening(account=name), NOW)
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    entry = StopFiredEntry("a" * 32, None, None, None, reading, "the day's loss read past it")
    _, view = journal.record(view, entry, NOW)
    seq = view.through.seq
    if blob:
        made = StopBlob(entry.firing, name, None, None, None, reading, entry.reason, seq)
        data = encode(made)
        tag = store.create(loss_stop_key(name), data, sha256_of(data))
        if stored:
            journal.record(view, StopStoredEntry(seq, tag), NOW)
    return journal, seq


def test_a_stop_clear_journals_the_clear_with_who_and_why_then_deletes_the_blob() -> None:
    store = Memory()
    released(store)
    _, seq = fired(store)
    code, out, err = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "confirmed"
    )
    assert (code, err) == (ithildin.DONE, "")
    assert out.splitlines() == [
        f"entry 4 journals the clear of the firing at entry {seq}, which fired because the day's "
        f"loss read past it, by {WHO}",
        f"deleted the stop's blob at {loss_stop_key(NAME)}",
    ]
    assert entries(store) == [StopClearedEntry(seq, "confirmed", BY)]
    assert loss_stop_key(NAME) not in store.blobs
    assert Journal(store, NAME).view().stop.standing is None


def test_a_stop_clear_completes_a_firing_with_no_blob_first() -> None:
    store = Memory()
    released(store)
    _, seq = fired(store, stored=False, blob=False)
    code, out, _ = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "confirmed"
    )
    assert code == ithildin.DONE
    assert out.splitlines()[0] == f"stored {loss_stop_key(NAME)} for the firing at entry {seq}"
    assert kinds(store)[-3:] == ["StopFiredEntry", "StopStoredEntry", "StopClearedEntry"]
    assert loss_stop_key(NAME) not in store.blobs


def test_a_stop_clear_journals_a_blob_no_entry_names_and_asks_for_a_second_run() -> None:
    store = Memory()
    released(store)
    journal = Journal(store, NAME, WRITER)
    journal.record(journal.view(), opening(account=NAME), NOW)
    blob = StopBlob("b" * 32, NAME, None, None, None, None, "written by hand", None)
    data = encode(blob)
    store.create(loss_stop_key(NAME), data, sha256_of(data))
    code, out, err = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "confirmed"
    )
    assert code == ithildin.REFUSED
    assert out.splitlines() == [
        "entry 2 journals the firing of a blob no entry names",
        "entry 3 journals its stop_stored",
    ]
    assert "entry 2 was journaled after this run began, because written by hand" in err
    assert kinds(store)[1:] == ["StopFiredEntry", "StopStoredEntry"]
    assert loss_stop_key(NAME) in store.blobs
    code, _, _ = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "read it"
    )
    assert code == ithildin.DONE
    view = Journal(store, NAME).view()
    assert view.stop.standing is None and "b" * 32 in view.stop.firings
    assert loss_stop_key(NAME) not in store.blobs


def test_a_stop_clear_journals_a_verdicts_firing_and_asks_for_a_second_run() -> None:
    """A verdict that read the loss past its stop stands alone until a firing is journaled."""
    store = Memory()
    released(store)
    journal = Journal(store, NAME, WRITER)
    order = planned(1, 1)
    for record in (opening(account=NAME), read(), decision(order), IntentEntry(3, order)):
        add(journal, record)
    made = verdict(order.client_order_id, approved=False, book=4)
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    add(journal, replace(made, verdict=replace(made.verdict, loss=reading)))
    assert Journal(store, NAME).view().stop.alone
    code, out, err = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "confirmed"
    )
    assert code == ithildin.REFUSED and "is entry 6, which fired because the verdict" in err
    assert out.splitlines()[0] == "entry 6 journals the firing of a verdict"
    assert kinds(store)[5:] == ["StopFiredEntry", "StopStoredEntry"]
    code, _, _ = run(
        store, "stop", "clear", "--account", NAME, "--fired", "6", "--reason", "read it"
    )
    assert code == ithildin.DONE
    assert kinds(store)[-1] == "StopClearedEntry"
    assert loss_stop_key(NAME) not in store.blobs


def test_a_new_firing_beside_a_cleared_firings_blob_is_stored_and_waits_for_a_second_run() -> None:
    """A clear's delete did not land, and a new firing came before its blob could be written."""
    store = Memory()
    released(store)
    journal, seq = fired(store)
    _, view = journal.record(journal.view(), StopClearedEntry(seq, "first", BY), NOW)
    entry = StopFiredEntry("c" * 32, None, None, None, None, "loss still past the stop")
    journal.record(view, entry, NOW)
    code, out, err = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "confirmed"
    )
    assert code == ithildin.REFUSED
    assert out.splitlines()[0] == f"deleted the blob a cleared firing left at {loss_stop_key(NAME)}"
    assert "is entry 5, which fired because loss still past the stop, not entry 2" in err
    assert "--fired 5 --reason <why>" in err
    assert kinds(store)[-1] == "StopStoredEntry" and loss_stop_key(NAME) in store.blobs
    code, out, _ = run(
        store, "stop", "clear", "--account", NAME, "--fired", "5", "--reason", "read it"
    )
    assert code == ithildin.DONE and "which fired because loss still past the stop" in out
    assert loss_stop_key(NAME) not in store.blobs


def test_a_stop_clear_after_a_clear_that_died_before_its_delete_only_deletes() -> None:
    store = Memory()
    released(store)
    journal, seq = fired(store)
    journal.record(journal.view(), StopClearedEntry(seq, "first try", BY), NOW)
    code, out, _ = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "again"
    )
    assert code == ithildin.DONE
    assert out == f"deleted the blob a cleared firing left at {loss_stop_key(NAME)}\n"
    assert len(entries(store)) == 1 and loss_stop_key(NAME) not in store.blobs


def test_a_stop_clear_with_nothing_standing_names_the_last_clear() -> None:
    store = Memory()
    released(store)
    code, out, _ = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert (code, out) == (ithildin.DONE, "nothing to do: no loss stop stands\n")
    journal, seq = fired(store)
    run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "confirmed")
    code, out, _ = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert out == f"nothing to do: no loss stop stands, and entry 4 cleared the last, by {WHO}\n"


def test_a_stop_clear_the_release_check_refuses_journals_no_clear_and_keeps_the_blob() -> None:
    store = Memory()
    released(store)
    fired(store)
    hub = Hub(holds={COMMIT: False})
    code, _, err = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x", hub=hub
    )
    assert code == ithildin.REFUSED and "does not read stop_cleared" in err
    assert entries(store) == [] and loss_stop_key(NAME) in store.blobs


def test_a_later_firings_blob_is_left_where_the_delete_meets_another_tag() -> None:
    store = Memory()
    released(store)
    fired(store)
    delete = store.delete_if_match

    def later(key: str, etag: str) -> None:
        store.blobs[key] = b"a later firing"
        delete(key, etag)

    store.delete_if_match = later  # type: ignore[method-assign]
    code, out, _ = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert code == ithildin.DONE
    assert out.splitlines()[-1] == (
        f"{loss_stop_key(NAME)} now holds another blob than that firing's, which stays and still "
        "stops new orders. Run the command again, which names the entry to clear"
    )
    assert store.blobs[loss_stop_key(NAME)] == b"a later firing"


def test_a_stop_clear_run_as_its_words_say_ends_a_firing_whose_blob_was_replaced() -> None:
    store = Memory()
    released(store)
    _, seq = fired(store)
    data = b"{}"
    store.blobs[loss_stop_key(NAME)] = data
    clear = ("stop", "clear", "--account", NAME, "--reason", "read it", "--fired")
    code, out, _ = run(store, *clear, str(seq))
    assert code == ithildin.DONE and "Run the command again" in out.splitlines()[-1]
    assert store.blobs[loss_stop_key(NAME)] == data
    # The second run journals the blob it finds as a firing, and names it.
    code, _, err = run(store, *clear, str(seq))
    assert code == ithildin.REFUSED
    second = Journal(store, NAME).view().stop.standing.seq
    assert second != seq and f"--fired {second} --reason" in err
    code, _, _ = run(store, *clear, str(second))
    assert code == ithildin.DONE
    assert loss_stop_key(NAME) not in store.blobs
    assert not Journal(store, NAME).view().stop.fired


# How the tool answers


def test_a_caller_sts_cannot_name_ends_unreached_before_any_write() -> None:
    store = store_with_halt()
    before = dict(store.blobs)

    def unknown() -> str:
        raise RuntimeError("STS did not name the caller (EndpointConnectionError)")

    code, out, err = run(
        store, "halt", "clear", "--account", NAME, HALT, "--reason", "x", caller=unknown
    )
    assert (code, out) == (ithildin.UNREACHABLE, "")
    assert err == "ithildin: not reached: STS did not name the caller (EndpointConnectionError)\n"
    assert store.blobs == before


def test_a_store_that_does_not_answer_is_one_line_and_its_own_code() -> None:
    store = store_with_halt()

    def down(key: str) -> bytes:
        from ithildinruntime.core import StoreUnavailable

        raise StoreUnavailable(key, "503 SlowDown")

    store.get = down  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.UNREACHABLE
    assert err.count("\n") == 1 and "503 SlowDown" in err and "Traceback" not in err


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["halt"],
        ["halt", "clear", "--account", NAME, HALT],
        ["stop", "clear", "--account", NAME, "--fired", "2", "--reason", "  "],
        ["stop", "clear", "--account", NAME, "--reason", "x"],
        ["stop", "clear", "--account", NAME, "--fired", "0", "--reason", "x"],
        ["stop", "clear", "--acc", NAME, "--reason", "x"],
    ],
)
def test_wrong_arguments_end_with_the_usage_code_on_one_line(argv: list[str]) -> None:
    code, out, err = run(Memory(), *argv)
    assert (code, out) == (ithildin.USAGE, "")
    assert err.startswith("ithildin: ") and err.count("\n") == 1


def test_the_tools_codes_are_its_own() -> None:
    codes = (ithildin.DONE, ithildin.REFUSED, ithildin.USAGE, ithildin.UNREACHABLE)
    assert (*codes, ithildin.UNSERVED) == (0, 1, 2, 3, 4)


def test_the_console_script_names_the_tool() -> None:
    from importlib.metadata import entry_points

    (found,) = [e for e in entry_points(group="console_scripts") if e.name == "ithildin"]
    assert found.value == "ithildinruntime.runtime.ithildin:run"


def test_the_stop_blob_reads_the_same_bytes_from_core() -> None:
    from ithildinruntime.execution.latch import StopBlob as LatchBlob

    made = StopBlob("a" * 32, NAME, None, None, None, None, "r", 3)
    assert LatchBlob is StopBlob and decode(encode(made), StopBlob) == made


# Round 1's findings: the checks and lines a lens showed no test held


@pytest.mark.parametrize("run_date", ["2026-12-01", "2026-11-30"])
def test_an_open_run_from_today_or_yesterday_must_read_the_kind(run_date: str) -> None:
    store = Memory()
    released(store)
    started = SupervisorStart(1, "shadow", run_date, "boot1", 1, OLD, NOW)
    put(store, supervisor_start_key("shadow", run_date, "boot1", 1), encode(started))
    put(store, deploy_record_key(OLD), json.dumps({"digest": OLD, "commit": OLDER}).encode())
    with pytest.raises(Refused, match=f"run {run_date} runs sha256:b+"):
        check(store, SHADOW, ["clear"], Hub(), NOW)


@pytest.mark.parametrize(
    ("status", "holds"),
    [("ahead", True), ("identical", True), ("behind", False), ("diverged", False)],
)
def test_only_ahead_or_identical_holds_the_reader(status: str, holds: bool) -> None:
    def gh(command, **_):
        return subprocess.CompletedProcess(command, 0, json.dumps({"status": status}), "")

    assert GhCli(run=gh).contains(COMMIT, READER) is holds


def test_a_halt_blob_that_is_not_json_refuses_the_clear() -> None:
    store = store_with_halt()
    put(store, f"accounts/{NAME}/halts/{HALT}.json", b'{"halt": {"unstored": [ TRUNCATED')
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.REFUSED and "is not a JSON object" in err
    assert [e for e in entries(store) if isinstance(e, ClearEntry)] == []


@pytest.mark.parametrize("kind", ["hold", "absent"])
def test_executions_own_halt_blobs_name_their_captures_where_the_tool_reads_them(kind: str) -> None:
    """The tool cannot import execution, so these write each halt type as execution does."""
    from ithildinruntime.execution.holds import HoldBlob
    from ithildinruntime.execution.lease import AbsentHalt

    store = store_with_halt()
    capture = BlobRef("runs/shadow/2026-12-01/20261201T194000Z/data/snapshot.json", "1" * 64)
    record = HaltRecord("the book and the broker differ", None, (), (), (capture,))
    at = datetime(2026, 12, 1, 19, 40, tzinfo=UTC)
    made = (
        HoldBlob(1, NAME, "book_differs", at, record)
        if kind == "hold"
        else AbsentHalt(1, NAME, 3, at, record)
    )
    put(store, f"accounts/{NAME}/halts/{HALT}.json", encode(made))
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.REFUSED and f"capture not yet stored at {capture.key}" in err


def test_a_store_that_refuses_by_policy_is_a_refusal_naming_who_may() -> None:
    store = store_with_halt(release_needs_blob=True)
    create = store.create

    def denied(key: str, data: bytes, sha256: str) -> str:
        from ithildinruntime.core import StoreUnavailable

        if key.startswith(f"accounts/{NAME}/releases/"):
            raise StoreUnavailable(key, "403 AccessDenied")
        return create(key, data, sha256)

    store.create = denied  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.REFUSED
    assert "the release blob" in err and "was not stored, and nothing was journaled" in err
    assert "the store refused this login (403 AccessDenied), and a rerun under it gets" in err


def test_a_store_that_does_not_answer_an_append_says_it_may_have_landed() -> None:
    store = store_with_halt()
    create = store.create

    def lost(key: str, data: bytes, sha256: str) -> str:
        from ithildinruntime.core import StoreUnavailable

        tag = create(key, data, sha256)
        if key.startswith(f"journal/{NAME}/"):
            raise StoreUnavailable(key, "no answer: read timeout")
        return tag

    store.create = lost  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.UNREACHABLE
    assert "the clear may not have been journaled (no answer: read timeout)" in err
    assert "A rerun reads what is stored first, and journals each entry at most once" in err
    store.create = create  # type: ignore[method-assign]
    code, out, _ = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.DONE and out.startswith(
        f"nothing to do: {HALT} is released, by entry 2"
    )


def test_a_delete_the_store_does_not_answer_says_a_rerun_deletes_it() -> None:
    store = Memory()
    released(store)
    fired(store)

    def down(key: str, etag: str) -> None:
        from ithildinruntime.core import StoreUnavailable

        raise StoreUnavailable(key, "503 SlowDown")

    store.delete_if_match = down  # type: ignore[method-assign]
    code, out, err = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert code == ithildin.UNREACHABLE and "journals the clear" in out
    assert "may not have been deleted. A rerun deletes it if it stands" in err
    del store.delete_if_match
    code, out, _ = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert code == ithildin.DONE and out.startswith("deleted the blob a cleared firing left")


def test_a_result_key_of_another_deployment_is_refused() -> None:
    given = "paper/2026-12-01/20261201T194000Z/risk"
    code, _, err = run(
        store_with_halt(), "halt", "clear", "--account", NAME, given, "--reason", "x"
    )
    assert code == ithildin.REFUSED and "names the deployment paper, not shadow" in err


def test_a_refused_firing_lists_the_firings_that_stand() -> None:
    other = "execution-book_differs-20261201T194000Z-2"
    code, _, err = run(
        store_with_halt(), "halt", "clear", "--account", NAME, other, "--reason", "x"
    )
    assert code == ithildin.REFUSED and f"The firings that stand are: {HALT}" in err


def test_a_workers_entry_on_the_clears_number_never_hides_a_clear_with_another_release() -> None:
    """An older clear with no release blob stands while the caps need one."""
    store = store_with_halt(release_needs_blob=True)
    journal = Journal(store, NAME, WRITER)
    journal.record(journal.view(), ClearEntry(HALT, None, "too early", BY), NOW)
    create = store.create

    def racing(key: str, data: bytes, sha256: str) -> str:
        if key.startswith(f"journal/{NAME}/") and "raced" not in store.blobs:
            store.blobs["raced"] = b"1"
            other = Journal(store, NAME, "a" * 32)
            other.record(
                other.view(), HoldEntry("execution-quote_fault-20261201T194000Z-1", "r"), NOW
            )
        return create(key, data, sha256)

    store.create = racing  # type: ignore[method-assign]
    code, out, _ = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "with blob")
    assert code == ithildin.DONE and out.splitlines()[-1] == "the release test releases it"
    clears = [e for e in entries(store) if isinstance(e, ClearEntry)]
    assert [c.reason for c in clears] == ["too early", "with blob"] and clears[-1].release


def test_two_stop_clears_racing_journal_one_clear_and_delete_the_blob() -> None:
    store = Memory()
    released(store)
    _, seq = fired(store)
    create = store.create

    def racing(key: str, data: bytes, sha256: str) -> str:
        if key.startswith(f"journal/{NAME}/") and "raced" not in store.blobs:
            store.blobs["raced"] = b"1"
            other = Journal(store, NAME, "a" * 32)
            other.record(other.view(), StopClearedEntry(seq, "theirs", BY), NOW)
        return create(key, data, sha256)

    store.create = racing  # type: ignore[method-assign]
    code, out, _ = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "mine"
    )
    assert code == ithildin.DONE
    assert out == f"deleted the blob a cleared firing left at {loss_stop_key(NAME)}\n"
    assert entries(store) == [StopClearedEntry(seq, "theirs", BY)]
    assert loss_stop_key(NAME) not in store.blobs


def test_a_reason_at_its_limit_and_an_arn_at_its_length_pass() -> None:
    from ithildinruntime.journal import REASON_LIMIT, past_bounds

    path = "x" * 1900
    assert past_bounds(ClearEntry("9", None, "r" * REASON_LIMIT, BY)) == ()
    assert past_bounds(ClearEntry("9", None, "r", f"arn:aws:sts::000000000000:{path}")) == ()
    assert past_bounds(ClearEntry("9", None, "r", f"arn:aws:sts::000000000000:{path}x"))
    assert past_bounds(ClearEntry("9", None, "r", BY + " x"))


def test_the_s3_delete_looks_the_blob_up_first_because_s3_answers_204_for_nothing() -> None:
    import boto3
    from botocore.config import Config
    from botocore.stub import Stubber

    from ithildinruntime.adapters import S3Store
    from ithildinruntime.core import BlobMissing

    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        config=Config(retries={"total_max_attempts": 1}),
    )
    with Stubber(client) as stub:
        stub.add_client_error("head_object", "404", http_status_code=404)
        with pytest.raises(BlobMissing):
            S3Store(client, "b").delete_if_match("k", '"t"')
        stub.assert_no_pending_responses()


def test_sts_names_the_caller_and_its_refusal_names_no_account(monkeypatch) -> None:
    import boto3
    from botocore.stub import Stubber

    from ithildinruntime.adapters import AwsClients, CallerUnknown

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    client = boto3.client("sts", region_name="us-east-1")
    clients = AwsClients("us-east-1")
    monkeypatch.setattr(clients._session, "client", lambda *_, **__: client)
    with Stubber(client) as stub:
        stub.add_response("get_caller_identity", {"Arn": BY, "UserId": "u", "Account": "0" * 12})
        assert clients.caller() == BY
        stub.add_client_error(
            "get_caller_identity",
            "AccessDenied",
            "User arn:aws:iam::123456789012:user/someone is not authorized",
            http_status_code=403,
        )
        with pytest.raises(CallerUnknown) as said:
            clients.caller()
    assert str(said.value) == "STS did not name the caller (ClientError)"


# What #425 adds: each account is reached through its own environment's AWS profile, and #474
# narrows the session the tool opens on each account's role to that account's bucket.

# The owner's profile, which `aws login` signs in, holds no credential here, as on a laptop that
# has not signed in. Each account's profile assumes its role from it.
CONFIG = """\
[profile ithildin-owner]
region = us-east-1

[profile ithildin-shadow]
role_arn = arn:aws:iam::000000000000:role/OrganizationAccountAccessRole
source_profile = ithildin-owner

[profile ithildin-paper]
role_arn = arn:aws:iam::111111111111:role/OrganizationAccountAccessRole
source_profile = ithildin-owner
"""
SIGNED_IN = CONFIG.replace(
    "[profile ithildin-owner]\nregion = us-east-1\n",
    "[profile ithildin-owner]\nregion = us-east-1\naws_access_key_id = OWNERKEY\n"
    "aws_secret_access_key = ownersecret\n",
)
SETUP = "docs/what-a-person-runs.md's `#### How to run the tool`"


@pytest.fixture
def aws_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A laptop's AWS config, with keys a runbook step exported still in the shell."""
    config = tmp_path / "config"
    config.write_text(CONFIG)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "EXPORTEDKEY")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "exported")
    return config


def sts_answers(monkeypatch: pytest.MonkeyPatch, answer) -> list[tuple[str | None, dict]]:
    """Stand STS in for `of_profile`: each `AssumeRole` is recorded and gets `answer`.

    `answer` is an error to raise, or None for a session's keys. Each record is the access key
    the source profile's session signs with, and what `AssumeRole` was asked.
    """
    import boto3

    from ithildinruntime.adapters import clients

    asked: list[tuple[str | None, dict]] = []

    class Sts:
        def __init__(self, key: str | None) -> None:
            self.key = key

        def assume_role(self, **given):
            asked.append((self.key, given))
            if answer is not None:
                raise answer
            keys = {"AccessKeyId": "ROLEKEY", "SecretAccessKey": "s", "SessionToken": "t"}
            return {"Credentials": keys}

    class Session(boto3.Session):
        def client(self, name: str, *args, **kwargs):
            if name != "sts":
                return super().client(name, *args, **kwargs)
            found = self.get_credentials()
            return Sts(None if found is None else found.access_key)

    monkeypatch.setattr(clients.boto3, "Session", Session)
    return asked


def unreached(argv: list[str]) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(argv, out=out, err=err)
    assert out.getvalue() == ""
    return code, err.getvalue()


STOP_CLEAR = ["stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x"]


def test_each_account_has_a_profile_named_for_its_environment() -> None:
    assert {
        a.name: ithildin.PROFILE.format(environment=a.environment) for a in ACCOUNTS.values()
    } == {
        "shadow1": "ithildin-shadow",
        "paper1": "ithildin-paper",
    }


@pytest.mark.parametrize("name", ["shadow1", "paper1"])
def test_the_tool_narrows_each_accounts_session_to_its_own_bucket(name: str, monkeypatch) -> None:
    import boto3

    from ithildinruntime.adapters import AwsClients

    # Another region than every account's, so a region the tool names itself shows.
    place = replace(account(name), region="eu-west-2")
    asked = []

    def opened(*given):
        asked.append(given)
        session = boto3.Session(aws_access_key_id="a", aws_secret_access_key="s")
        return AwsClients._of(session)

    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    monkeypatch.setattr(ithildin, "of_profile", opened)
    made = ithildin._tools(place)
    assert made.store._bucket == place.bucket
    [(profile, region, policy, session)] = asked
    assert (profile, region, session) == (f"ithildin-{place.environment}", "eu-west-2", "ithildin")
    assert json.loads(policy) == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["s3:DeleteObject", "s3:GetObject", "s3:PutObject"],
                "Resource": f"arn:aws:s3:::{place.bucket}/*",
            },
            {
                "Effect": "Allow",
                "Action": ["s3:ListBucket"],
                "Resource": f"arn:aws:s3:::{place.bucket}",
            },
            {"Effect": "Deny", "Action": ["kms:*", "ssm:*", "sts:*"], "Resource": "*"},
        ],
    }


def test_keys_exported_into_the_shell_never_reach_assume_role(aws_config, monkeypatch) -> None:
    aws_config.write_text(SIGNED_IN)
    asked = sts_answers(monkeypatch, None)
    place = account("paper1")
    made = ithildin._tools(place)
    assert asked == [
        (
            "OWNERKEY",
            {
                "RoleArn": "arn:aws:iam::111111111111:role/OrganizationAccountAccessRole",
                "RoleSessionName": "ithildin",
                "Policy": ithildin._policy(place.bucket),
            },
        )
    ]
    clients = made.caller.__self__
    assert clients._session.get_credentials().access_key == "ROLEKEY"
    assert made.store._bucket == "ithildin-runtime-paper"


def test_with_no_aws_login_the_tool_names_the_profile_to_sign_in_to(aws_config) -> None:
    assert unreached(STOP_CLEAR) == (
        ithildin.UNREACHABLE,
        "ithildin: not reached: no AWS login was found for profile ithildin-shadow. Sign in "
        "with aws login --profile ithildin-owner and run it again\n",
    )


@pytest.mark.parametrize(
    "paper",
    [
        # Keys and no role: the profile names no role, so nothing narrows it.
        "aws_access_key_id = PAPERKEY\naws_secret_access_key = papersecret\n",
        # A role assumed from the environment's keys, which botocore would open unnarrowed.
        "role_arn = arn:aws:iam::111111111111:role/Admin\ncredential_source = Environment\n",
    ],
)
def test_a_profile_the_tool_cannot_narrow_names_the_step_that_sets_it_up(
    aws_config, paper: str
) -> None:
    aws_config.write_text(
        CONFIG.split("[profile ithildin-paper]")[0] + "[profile ithildin-paper]\n" + paper
    )
    code, said = unreached(
        ["stop", "clear", "--account", "paper1", "--fired", "2", "--reason", "x"]
    )
    assert code == ithildin.UNREACHABLE
    assert said == (
        "ithildin: not reached: the AWS profile ithildin-paper names no role and source_profile "
        "to assume it from, so its session cannot be narrowed. Set it "
        f"up as {SETUP} says, and run it again\n"
    )
    assert "111111111111" not in said


def test_a_missing_profile_is_refused_in_one_line_naming_it(aws_config) -> None:
    aws_config.write_text(CONFIG.split("[profile ithildin-paper]")[0])
    assert unreached([*STOP_CLEAR[:2], "--account", "paper1", *STOP_CLEAR[4:]]) == (
        ithildin.UNREACHABLE,
        "ithildin: not reached: no AWS profile ithildin-paper was found. Add it to ~/.aws/config "
        f"as {SETUP} says, and run it again\n",
    )


def test_a_missing_source_profile_is_named_as_the_profile_to_add(aws_config) -> None:
    aws_config.write_text(
        "[profile ithildin-shadow]" + CONFIG.split("[profile ithildin-shadow]")[1]
    )
    assert unreached(STOP_CLEAR) == (
        ithildin.UNREACHABLE,
        "ithildin: not reached: no AWS profile ithildin-owner was found. Add it to ~/.aws/config "
        f"as {SETUP} says, and run it again\n",
    )


NOT_OPENED = (
    "ithildin: not reached: the role of profile ithildin-shadow was not opened ({}). Sign in "
    "again with aws login --profile ithildin-owner where the login has expired, or check that "
    f"ithildin-owner may assume the role, as {SETUP} says, and run it again\n"
)


def test_sts_refusing_the_role_is_named_by_its_code_alone(aws_config, monkeypatch) -> None:
    from botocore.exceptions import ClientError

    aws_config.write_text(SIGNED_IN)
    message = "User arn:aws:iam::222222222222:user/o is not authorized on 000000000000"
    error = ClientError({"Error": {"Code": "AccessDenied", "Message": message}}, "AssumeRole")
    sts_answers(monkeypatch, error)
    assert unreached(STOP_CLEAR) == (ithildin.UNREACHABLE, NOT_OPENED.format("AccessDenied"))


@pytest.mark.parametrize("error", ["EndpointConnectionError", "ReadTimeoutError"])
def test_an_sts_that_does_not_answer_is_named_by_its_type(
    aws_config, monkeypatch, error: str
) -> None:
    from botocore import exceptions

    aws_config.write_text(SIGNED_IN)
    sts_answers(monkeypatch, getattr(exceptions, error)(endpoint_url="https://sts.amazonaws.com"))
    assert unreached(STOP_CLEAR) == (ithildin.UNREACHABLE, NOT_OPENED.format(error))


def test_an_error_of_the_logins_own_refresh_is_no_refusal_of_the_role(
    aws_config, monkeypatch
) -> None:
    """A login's refresh runs while `AssumeRole` is signed, and its errors are the login's.

    botocore raises a `ValidationException` of the refresh, and signs with the login it
    holds after a throttled one.
    """
    from botocore.exceptions import ClientError

    aws_config.write_text(SIGNED_IN)
    refused = {"Error": {"Code": "ValidationException", "Message": "bad request"}}
    for error in (ClientError(refused, "CreateOAuth2Token"), RuntimeError("no session")):
        sts_answers(monkeypatch, error)
        assert unreached(STOP_CLEAR) == (
            ithildin.UNREACHABLE,
            "ithildin: not reached: the AWS login of profile ithildin-shadow could not be loaded "
            f"({type(error).__name__}). Sign in with aws login --profile ithildin-owner and run "
            "it again\n",
        )


def test_no_login_names_the_source_profile_to_sign_in_to(aws_config) -> None:
    from ithildinruntime.adapters import NoLogin, clients

    with pytest.raises(NoLogin) as raised:
        clients.of_profile("ithildin-shadow", "us-east-1", ithildin._policy("b"), "ithildin")
    assert raised.value.profile == "ithildin-owner"


def test_the_policy_allows_every_s3_call_the_store_makes() -> None:
    """Each client call in `adapters.S3Store` maps to an S3 action, and `_policy` allows it.

    A call the map does not name fails here, so a new call to S3 says what it needs.
    """
    import ast

    from ithildinruntime.adapters import s3

    needs = {
        "put_object": "s3:PutObject",
        "get_object": "s3:GetObject",
        "head_object": "s3:GetObject",
        "delete_object": "s3:DeleteObject",
        "list_objects_v2": "s3:ListBucket",
    }
    called = set()
    for node in ast.walk(ast.parse(Path(s3.__file__).read_text())):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = node.func.value
        if isinstance(owner, ast.Attribute) and owner.attr == "_client":
            if node.func.attr == "get_paginator":
                called.add(node.args[0].value)
            else:
                called.add(node.func.attr)
    assert called == set(needs)
    allowed = {
        action
        for each in json.loads(ithildin._policy("b"))["Statement"]
        if each["Effect"] == "Allow"
        for action in each["Action"]
    }
    assert {needs[call] for call in called} == allowed


def test_bare_commands_reach_every_account_through_its_own_profile(aws_config) -> None:
    """Paper's missing profile says so on paper's line, and shadow's missing login on shadow's."""
    aws_config.write_text(CONFIG.split("[profile ithildin-paper]")[0])
    for argv in (["status"], ["halt", "explain"]):
        out, err = io.StringIO(), io.StringIO()
        assert ithildin.main(argv, out=out, err=err) == ithildin.UNREACHABLE
        assert err.getvalue().splitlines() == [
            "ithildin: shadow1: not reached: no AWS login was found for profile ithildin-shadow. "
            "Sign in with aws login --profile ithildin-owner and run it again",
            "ithildin: paper1: not reached: no AWS profile ithildin-paper was found. Add it to "
            f"~/.aws/config as {SETUP} says, and run it again",
        ]


def past_verdict_alone(store: Memory) -> Journal:
    """A journal whose last entry is a verdict that read the day's loss past its stop."""
    journal = Journal(store, NAME, WRITER)
    order = planned(1, 1)
    for record in (opening(account=NAME), read(), decision(order), IntentEntry(3, order)):
        add(journal, record)
    made = verdict(order.client_order_id, approved=False, book=4)
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    add(journal, replace(made, verdict=replace(made.verdict, loss=reading)))
    return journal


def test_a_firing_a_worker_journals_while_the_run_goes_on_is_not_cleared_in_that_run() -> None:
    """The latch's settle wins the race to journal the verdict's firing, under its own id."""
    store = Memory()
    released(store)
    past_verdict_alone(store)
    create = store.create

    def racing(key: str, data: bytes, sha256: str) -> str:
        if key.startswith(f"journal/{NAME}/") and "raced" not in store.blobs:
            store.blobs["raced"] = b"1"
            worker = Journal(store, NAME, "a" * 32)
            view = worker.view()
            worker.record(
                view, StopFiredEntry("d" * 32, None, None, None, None, "the latch's"), NOW
            )
        return create(key, data, sha256)

    store.create = racing  # type: ignore[method-assign]
    # The worker's firing took entry 6, the number the person named, after the run began.
    code, _, err = run(store, "stop", "clear", "--account", NAME, "--fired", "6", "--reason", "x")
    assert code == ithildin.REFUSED and "entry 6 was journaled after this run began" in err
    assert "StopClearedEntry" not in kinds(store) and loss_stop_key(NAME) in store.blobs


def test_a_blob_a_worker_creates_between_the_runs_read_and_its_create_is_stored_once() -> None:
    store = Memory()
    released(store)
    _, seq = fired(store, stored=False, blob=False)
    create = store.create

    def racing(key: str, data: bytes, sha256: str) -> str:
        if key == loss_stop_key(NAME) and "raced" not in store.blobs:
            store.blobs["raced"] = b"1"
            create(key, data, sha256)
        return create(key, data, sha256)

    store.create = racing  # type: ignore[method-assign]
    code, out, _ = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert code == ithildin.DONE and "stored " not in out
    assert kinds(store).count("StopStoredEntry") == 1 and kinds(store)[-1] == "StopClearedEntry"
    assert loss_stop_key(NAME) not in store.blobs and seq


def test_a_release_check_that_refuses_before_a_verdicts_firing_journals_nothing() -> None:
    store = Memory()
    released(store)
    past_verdict_alone(store)
    before = kinds(store)
    code, _, err = run(
        store,
        "stop",
        "clear",
        "--account",
        NAME,
        "--fired",
        "2",
        "--reason",
        "x",
        hub=Hub(holds={COMMIT: False}),
    )
    assert code == ithildin.REFUSED and "does not read stop_cleared" in err
    assert kinds(store) == before and loss_stop_key(NAME) not in store.blobs


def test_only_a_403_is_a_refusal_and_another_answer_may_answer_on_a_rerun() -> None:
    store = store_with_halt(release_needs_blob=True)
    create = store.create

    def missing_bucket(key: str, data: bytes, sha256: str) -> str:
        from ithildinruntime.core import StoreUnavailable

        if key.startswith(f"accounts/{NAME}/releases/"):
            raise StoreUnavailable(key, "404 NoSuchBucket")
        return create(key, data, sha256)

    store.create = missing_bucket  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.UNREACHABLE and "refused this login" not in err
    assert "(404 NoSuchBucket). Run the command again once the store answers" in err


def test_a_firing_that_replaces_the_one_first_read_is_refused_then_cleared_by_one_rerun() -> None:
    """Another person clears the firing this run read, and a worker fires a new one, mid-run."""
    store = Memory()
    released(store)
    _, seq = fired(store)
    create = store.create

    def racing(key: str, data: bytes, sha256: str) -> str:
        if key.startswith(f"journal/{NAME}/") and "raced" not in store.blobs:
            store.blobs["raced"] = b"1"
            other = Journal(store, NAME, "a" * 32)
            _, view = other.record(other.view(), StopClearedEntry(seq, "theirs", BY), NOW)
            new = StopFiredEntry("e" * 32, None, None, None, None, "the latch's new firing")
            other.record(view, new, NOW)
        return create(key, data, sha256)

    store.create = racing  # type: ignore[method-assign]
    code, _, err = run(
        store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "mine"
    )
    assert code == ithildin.REFUSED
    assert "is entry 5, which fired because the latch's new firing, not entry 2" in err
    assert [e for e in entries(store)] == [StopClearedEntry(seq, "theirs", BY)]
    store.create = create  # type: ignore[method-assign]
    code, out, _ = run(
        store, "stop", "clear", "--account", NAME, "--fired", "5", "--reason", "read it"
    )
    assert code == ithildin.DONE and "which fired because the latch's new firing" in out
    assert Journal(store, NAME).view().stop.standing is None
    assert loss_stop_key(NAME) not in store.blobs


def test_a_refused_delete_says_the_clear_is_journaled_and_the_stop_still_reads_fired() -> None:
    store = Memory()
    released(store)
    fired(store)

    def denied(key: str, etag: str) -> None:
        from ithildinruntime.core import StoreUnavailable

        raise StoreUnavailable(key, "403 AccessDenied")

    store.delete_if_match = denied  # type: ignore[method-assign]
    code, out, err = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert code == ithildin.REFUSED and "journals the clear" in out
    assert "the clear of the firing this blob held is journaled, but the stop's blob" in err
    assert "the gate still reads the stop as fired" in err and loss_stop_key(NAME) in store.blobs
    assert "It deletes this blob, and clears no firing but the one --fired names" in err


def test_a_refused_append_says_it_was_not_journaled_and_who_may() -> None:
    store = store_with_halt()
    create = store.create

    def denied(key: str, data: bytes, sha256: str) -> str:
        from ithildinruntime.core import StoreUnavailable

        if key.startswith(f"journal/{NAME}/"):
            raise StoreUnavailable(key, "403 AccessDenied")
        return create(key, data, sha256)

    store.create = denied  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.REFUSED and "the clear was not journaled: the store refused" in err
    assert "the owner's role may write the journal" in err


def test_a_refused_firing_names_a_blob_no_clear_can_name() -> None:
    store = store_with_halt()
    put(store, f"accounts/{NAME}/halts/a.json", b"{}")
    other = "execution-book_differs-20261201T194000Z-2"
    code, _, err = run(store, "halt", "clear", "--account", NAME, other, "--reason", "x")
    assert code == ithildin.REFUSED
    assert f"accounts/{NAME}/halts/a.json holds as well, a blob no clear can name" in err


def test_a_refused_read_names_no_write_permission() -> None:
    store = store_with_halt()

    def denied(key: str) -> bytes:
        from ithildinruntime.core import StoreUnavailable

        raise StoreUnavailable(key, "403 AccessDenied")

    store.get = denied  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.REFUSED and "is #11's" in err and "may write the journal" not in err


@pytest.mark.parametrize(
    ("stored", "blob", "said"),
    [
        (True, True, "the clear was not journaled"),
        (False, True, "its stop_stored was not journaled"),
        (False, False, "accounts/shadow1/stop.json was not stored"),
    ],
)
def test_a_refused_write_in_stop_clear_says_it_was_not_made_and_who_may(
    stored: bool, blob: bool, said: str
) -> None:
    store = Memory()
    released(store)
    fired(store, stored=stored, blob=blob)
    create = store.create

    def denied(key: str, data: bytes, sha256: str) -> str:
        from ithildinruntime.core import StoreUnavailable

        if key.startswith(f"journal/{NAME}/") or key == loss_stop_key(NAME):
            raise StoreUnavailable(key, "403 AccessDenied")
        return create(key, data, sha256)

    store.create = denied  # type: ignore[method-assign]
    code, _, err = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert code == ithildin.REFUSED
    assert f"{said}: the store refused this login" in err
    assert "the owner's role may write the journal" in err


def test_a_hand_delete_of_the_leftover_blob_leaves_a_new_firing_for_its_own_run() -> None:
    """The owner deletes a cleared firing's leftover blob by hand, and a new firing stands."""
    store = Memory()
    released(store)
    journal, seq = fired(store)
    _, view = journal.record(journal.view(), StopClearedEntry(seq, "meant for 2", BY), NOW)
    journal.record(view, StopFiredEntry("c" * 32, None, None, None, None, "a new loss"), NOW)
    store.delete_if_match(loss_stop_key(NAME), store.head(loss_stop_key(NAME)).etag)
    code, _, err = run(store, "stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x")
    assert code == ithildin.REFUSED and "is entry 5, which fired because a new loss" in err
    assert [e for e in entries(store)] == [StopClearedEntry(seq, "meant for 2", BY)]


def test_a_refused_append_after_a_release_blob_says_the_blob_was_stored() -> None:
    store = store_with_halt(release_needs_blob=True)
    create = store.create

    def denied(key: str, data: bytes, sha256: str) -> str:
        from ithildinruntime.core import StoreUnavailable

        if key.startswith(f"journal/{NAME}/"):
            raise StoreUnavailable(key, "403 AccessDenied")
        return create(key, data, sha256)

    store.create = denied  # type: ignore[method-assign]
    code, _, err = run(store, "halt", "clear", "--account", NAME, HALT, "--reason", "x")
    assert code == ithildin.REFUSED
    assert "the clear was not journaled, after the release blob " in err and " was stored:" in err
