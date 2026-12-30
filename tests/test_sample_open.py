"""`ithildin sample open` and `ithildin sample withdraw`: what opens a sample, and what refuses.

Each command runs against two stores in memory, paper's and shadow's, and a GitHub that hands
out folders in place of commits. The folders are copies of this repository's own files, with
paper's account running the strategy and one registration beside it, so every answer comes from
the code a real opening reads.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.core import (
    DRILL_RECORD_FORMAT,
    DRILLS,
    LIVE_GAPS,
    OPENING_ALARMS,
    PAPER_GAPS,
    DrillRecord,
    Halt,
    KeyExists,
    OpeningAlarm,
    SampleNeverOpened,
    SampleOpened,
    StoreUnavailable,
    SupervisorStart,
    account_halt_key,
    bundle_pin_key,
    caps_key,
    decision_path_version,
    decode,
    deploy_record_key,
    drill_record_key,
    encode,
    kill_switch_key,
    load_strategies,
    loss_stop_key,
    off_switch_key,
    open_samples,
    parse_caps,
    promotion_record_key,
    release_pin_key,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
    strategy_halt_key,
    supervisor_start_key,
)
from ithildinruntime.journal import (
    IntentEntry,
    Journal,
    SampleEndedEntry,
    SampleOpenedEntry,
)
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.deployment import SESSION_TIMER
from ithildinruntime.runtime.ithildin import samples
from ithildinruntime.runtime.ithildin.approving import Approving
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.release_check import Unreachable
from tests import test_retiring_check as retiring
from tests.support import gates, journals
from tests.support.journals import BY, CHAN, Memory, add, cancel, opening, planned, started
from tests.support.order_world import caps_blob
from tests.support.starts import format_one
from tests.test_registration import COMMENT, COMPLETE, toml

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = Path("src/ithildinruntime")
PAPER, NAME, WRITER = "paper1", "chan-1", "f" * 32
# Monday evening, after the close, with the sample to open on Tuesday.
NOW = datetime(2026, 12, 28, 22, 0, tzinfo=UTC)
DAY = date(2026, 12, 29)
SECOND = timedelta(seconds=1)
RELEASE, DRILLED = "c" * 40, "d" * 40
PINNED, SHOWN = "sha256:" + "a" * 64, "sha256:" + "b" * 64
OPENED_KEY, ENDED_KEY = sample_opened_key(PAPER, NAME), sample_ended_key(PAPER, NAME)
DRILL_AT = datetime(2026, 12, 21, 21, 0, tzinfo=UTC)
CAPS = caps_blob(gates.caps(), PAPER)
FILES = f"{PACKAGE}/registrations"


def _document(package: Path, **changes: object) -> dict:
    (strategy,) = load_strategies(package / "strategies", [CHAN])
    gaps = [{"gap": gap, "accepted": COMMENT} for gap in (*PAPER_GAPS, *LIVE_GAPS)]
    return {
        **COMPLETE,
        "strategy": CHAN,
        "opens_on": DAY,
        "decision_path": decision_path_version(strategy, package),
        "accepted_gaps": gaps,
        **changes,
    }


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) >= 1, f"{path.name} holds no {old!r}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The repository as every commit holds it, with paper running the registered strategy."""
    root = tmp_path_factory.mktemp("commit")
    skipped = shutil.ignore_patterns("__pycache__", "*.csv", "*.parquet")
    for folder in (
        PACKAGE,
        Path("host/shadow/systemd"),
        Path("host/shadow/journald.conf.d"),
        Path("infra/modules/bootstrap/tests/policies"),
    ):
        shutil.copytree(ROOT / folder, root / folder, ignore=skipped)
    shutil.copy(ROOT / "host/ithildin_provision.py", root / "host")
    table = root / PACKAGE / "core/accounts.py"
    text = table.read_text(encoding="utf-8")
    at = text.index(f'name="{PAPER}"')
    listed = re.sub(
        r"strategies=\([^)]*\)", f'strategies=("{CHAN}", "drill_rest")', text[at:], count=1
    )
    table.write_text(text[:at] + listed, encoding="utf-8")
    (root / FILES).mkdir(exist_ok=True)
    (root / FILES / f"{NAME}.toml").write_bytes(toml(_document(root / PACKAGE)))
    return root


class Hub:
    """A GitHub holding one folder for each commit, whose every release reads every kind."""

    def __init__(self, base: Path) -> None:
        self.trees: dict[str, Path] = {"main": base, RELEASE: base, DRILLED: base}
        self.reads = True
        self.asked: list[str] = []

    def merge_commit(self, pull_request: int) -> str | None:
        return f"{pull_request:040d}"

    def contains(self, commit: str, reader: str) -> bool:
        assert commit == RELEASE
        return self.reads

    def tree(self, ref: str, into: Path) -> Path:
        assert not any(into.iterdir())
        self.asked.append(ref)
        if ref not in self.trees:
            raise Unreachable(f"GitHub gave no archive of the repository at {ref}")
        return self.trees[ref]


def put(store: Memory, key: str, data: bytes) -> None:
    store.blobs[key] = data
    store._keys = sorted(store.blobs)


def _admitted(store: Memory, key: str, digest: str, commit: str) -> None:
    put(store, key, json.dumps({"format": 1, "digest": digest, "commit": commit}).encode())


@dataclass
class World:
    """Paper and shadow on the evening before the session, with nothing left to refuse."""

    folder: Path
    hub: Hub
    now: datetime = NOW
    paper: Memory = field(default_factory=Memory)
    shadow: Memory = field(default_factory=Memory)
    writes: list[str] = field(default_factory=list)
    # The repository that approves a bundle, which no opening of the image's asks about.
    approver: Callable[[], Approving] = lambda: pytest.fail("the approving repository was asked")

    def __post_init__(self) -> None:
        put(self.paper, release_pin_key(), json.dumps({"digest": PINNED}).encode())
        put(self.paper, bundle_pin_key(), b'{"strategies": "image"}')
        _admitted(self.paper, promotion_record_key(PINNED), PINNED, RELEASE)
        put(self.paper, caps_key(PAPER), CAPS)
        add(self.journal(), opening(account=PAPER), NOW - timedelta(days=9))
        _admitted(self.shadow, deploy_record_key(SHOWN), SHOWN, DRILLED)
        self.drill()
        self.topic()

    def journal(self, writer: str = WRITER) -> Journal:
        return Journal(self.paper, PAPER, writer)

    def topic(self, at: datetime = DRILL_AT, **how) -> None:
        """The drill of paper's own push topic, which paper's store holds."""
        how = {"environment": "paper", "deployment": "paper", "digest": PINNED, **how}
        self.drill("push-topic", at, self.paper, **how)

    def drill(
        self,
        name: str = "claim-wait-long",
        at: datetime = DRILL_AT,
        store: Memory | None = None,
        **how,
    ) -> None:
        row = DRILLS[name]
        told = {
            "held": True, "push": True, "email": None, "digest": SHOWN, "environment": "shadow",
            "deployment": "shadow", **how,
        }  # fmt: skip
        record = DrillRecord(
            format=DRILL_RECORD_FORMAT, drill=name, row=row.row, gate=row.gate,
            session=at.date().isoformat(), at=at, by=BY, note="it paged", **told,
        )  # fmt: skip
        put(store or self.shadow, drill_record_key(name, at), encode(record))

    def copy(self, *refs: str) -> Path:
        """One new folder for the commits `refs`, which a test then edits."""
        root = self.folder / str(len(list(self.folder.iterdir())))
        shutil.copytree(self.hub.trees[refs[0]], root)
        for ref in refs:
            self.hub.trees[ref] = root
        return root

    def register(self, *refs: str, name: str = NAME, **changes: object) -> None:
        """The registration `name` with these keys changed, at each of `refs`."""
        root = self.copy(*refs)
        document = _document(root / PACKAGE, **changes)
        (root / FILES / f"{name}.toml").write_bytes(toml(document))

    def tools(self, store: Memory) -> Tools:
        return Tools(store, lambda: BY, self.hub, lambda: self.now, writer=WRITER)

    def run(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        stores = {"paper1": self.paper, "shadow1": self.shadow}
        code = ithildin.main(
            list(argv),
            tools=lambda place: self.tools(stores[place.name]),
            readers=lambda place: self.tools(stores[place.name]),
            approver=self.approver,
            out=out,
            err=err,
        )
        return code, out.getvalue(), err.getvalue()

    def open(self, *more: str, name: str = NAME) -> tuple[int, str, str]:
        return self.run("sample", "open", "--registration", name, *more)

    def withdraw(self, name: str = NAME) -> tuple[int, str, str]:
        return self.run("sample", "withdraw", "--registration", name, "--reason", "a crash")

    def opened(self) -> list[SampleOpenedEntry]:
        return list(self.journal().view().samples.values())


@pytest.fixture
def world(base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    # Every alarm the list still waits on reads as built, so these tests hold whatever a later
    # pull request builds. The tests of the list set their own.
    built = tuple(replace(one, waits_on=None) for one in OPENING_ALARMS)
    monkeypatch.setattr(samples, "OPENING_ALARMS", built)
    return World(tmp_path, Hub(base))


def refusals(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("refuses: ")]


def test_an_opening_writes_its_record_then_its_entry_and_says_so(world: World) -> None:
    code, out, err = world.open()
    assert (code, err, refusals(out)) == (ithildin.DONE, "", [])
    data = (world.hub.trees["main"] / FILES / f"{NAME}.toml").read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    (entry,) = world.opened()
    assert (entry.registration, entry.registration_sha256, entry.strategy) == (NAME, sha, CHAN)
    assert (entry.session, entry.by, entry.caps_sha256) == (DAY, BY, sha256_of(CAPS))
    assert entry.caps == encode(parse_caps(CAPS, PAPER))
    assert entry.decision_path == _document(world.hub.trees["main"] / PACKAGE)["decision_path"]
    stored = decode(world.paper.blobs[OPENED_KEY], SampleOpened)
    assert stored == SampleOpened(1, PAPER, NAME, sha, NOW, BY)
    assert "entry 2 opens the sample chan-1 of chan_bollinger on paper1" in out
    assert [one.registration for one in open_samples(world.paper, PAPER)] == [NAME]
    # Each commit's files are fetched once, however many answers read them.
    assert sorted(world.hub.asked) == sorted(["main", RELEASE, DRILLED])


def test_a_check_says_every_answer_and_writes_nothing(world: World) -> None:
    before = dict(world.paper.blobs)
    code, out, err = world.open("--check")
    assert (code, err) == (ithildin.DONE, "") and world.paper.blobs == before
    assert "could open now on paper1. --check wrote nothing" in out
    for said in (
        "chan-1 is on main and in paper's release, byte for byte",
        "the session of 2026-12-29 is next and has not started",
        "paper1 runs chan_bollinger",
        f"the registration links {COMMENT} for the gap 'frozen quote'",
        "the kill switch is clear",
        "the loss stop has not fired",
        "no halt, unmatched entry or fill in dispute holds the account",
        "no other sample is open on paper1",
        "chan_bollinger is switched on",
        "chan_bollinger holds no position and has no working order",
        "no cost term of chan_bollinger is a placeholder",
        "unchanged since",
    ):
        assert f"holds: {said}" in out or said in out, said


def test_a_check_reads_paper_through_a_session_that_can_only_read(world: World) -> None:
    def writer(place: object) -> Tools:
        raise AssertionError("--check opened a session that can write")

    out = io.StringIO()
    code = ithildin.main(
        ["sample", "open", "--registration", NAME, "--check"],
        tools=writer,
        readers=lambda p: world.tools(world.paper if p.name == PAPER else world.shadow),
        out=out,
    )
    assert code == ithildin.DONE


def _start(world: World) -> None:
    run = DAY.isoformat()
    start = SupervisorStart(1, "paper", run, "boot1", 1, PINNED, NOW)
    put(world.paper, supervisor_start_key("paper", run, "boot1", 1), format_one(start))


def _position(world: World) -> None:
    journal, order = world.journal(), planned(1, 3)
    add(journal, journals.read(), NOW)
    add(journal, journals.decision(order), NOW)
    for record in journals.route("Filled", order):
        add(journal, record, NOW)


def _working(world: World) -> None:
    journal, order = world.journal(), planned(1, 3)
    add(journal, journals.read(), NOW)
    add(journal, journals.decision(order), NOW)
    for record in journals.route("Acknowledged", order):
        add(journal, record, NOW)


def _other_registered(world: World) -> str:
    """The registration `other-1` on main, and the SHA-256 of its file."""
    root = world.copy("main")
    data = toml(_document(root / PACKAGE, opens_on=date(2026, 12, 7)))
    (root / FILES / "other-1.toml").write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def _another_sample(world: World) -> None:
    add(world.journal(), _entry("other-1", _other_registered(world)), NOW)


def _entry(name: str, registered: str = "a" * 64) -> SampleOpenedEntry:
    sha = "a" * 64
    return SampleOpenedEntry(name, registered, CHAN, sha, date(2026, 12, 7), b"{}", sha, BY)


def _ended_sample(world: World, registered: str | None = None) -> None:
    journal = world.journal()
    sha = _other_registered(world) if registered is None else registered
    first = add(journal, _entry("other-1", sha), NOW)
    add(journal, SampleEndedEntry(first, "retired", "the fall reached its limit"), NOW)


def _others_record(world: World) -> None:
    record = SampleOpened(1, PAPER, "other-1", "a" * 64, NOW, BY)
    put(world.paper, sample_opened_key(PAPER, "other-1"), encode(record))


def _strategy_halt(world: World, cause: str = "unclean_stop", strategy: str = CHAN) -> None:
    put(
        world.paper,
        strategy_halt_key(PAPER, strategy, "supervisor", cause, DRILL_AT, 1),
        b"{}",
    )


def _account_halt(world: World) -> None:
    put(world.paper, account_halt_key(PAPER, "execution", "book_differs", DRILL_AT, 1), b"{}")


def _end_file(world: World, name: str = NAME, cause: str = "never_opened") -> None:
    root = world.copy("main")
    data = (root / FILES / f"{name}.toml").read_bytes()
    end = {
        "format": 1, "registration": hashlib.sha256(data).hexdigest(), "cause": cause,
        "reason": "paper did not trade", "declared_on": date(2026, 12, 27),
    }  # fmt: skip
    (root / FILES / f"{name}.end.toml").write_bytes(toml(end))


def _no_registration(world: World) -> None:
    root = world.copy("main")
    (root / FILES / f"{NAME}.toml").unlink()


def _not_in_release(world: World) -> None:
    root = world.copy(RELEASE)
    (root / FILES / f"{NAME}.toml").unlink()


def _release_differs(world: World) -> None:
    root = world.copy(RELEASE)
    path = root / FILES / f"{NAME}.toml"
    path.write_bytes(path.read_bytes() + b"# a word more\n")


def _unlisted(world: World) -> None:
    root = world.copy(RELEASE)
    _edit(root / PACKAGE / "core/accounts.py", f'("{CHAN}", "drill_rest")', '("drill_rest",)')


def _placeholder(world: World) -> None:
    """A cost term's source is a setting, so the registration names the path that holds it."""
    root = world.copy("main", RELEASE)
    path = root / PACKAGE / f"strategies/{CHAN}.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(re.sub(r'(?m)^source = "', 'source = "Placeholder: ', text, count=1))
    (root / FILES / f"{NAME}.toml").write_bytes(toml(_document(root / PACKAGE)))


def _no_costs(world: World) -> None:
    root = world.copy("main", RELEASE)
    path = root / PACKAGE / f"strategies/{CHAN}.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("[[cost.USO]]", "[[cost.GLD]]"))
    (root / FILES / f"{NAME}.toml").write_bytes(toml(_document(root / PACKAGE)))


def _path_moved(world: World) -> None:
    root = world.copy(RELEASE)
    _edit(root / PACKAGE / f"strategies/{CHAN}.toml", "max_open_orders = 4", "max_open_orders = 3")


def _signal_moved(world: World) -> None:
    root = world.copy(RELEASE)
    path = root / PACKAGE / "alpha/bollinger.py"
    path.write_bytes(path.read_bytes() + b"MORE = 1\n")


def _rules_differ(world: World, file: str = "core/drills.py") -> None:
    root = world.copy(RELEASE)
    path = root / PACKAGE / file
    path.write_bytes(path.read_bytes() + b"# later\n")


def _no_drill(world: World) -> None:
    world.shadow.blobs.pop(drill_record_key("claim-wait-long", DRILL_AT))
    world.shadow._keys = sorted(world.shadow.blobs)


def _unmatched(world: World) -> None:
    journal = world.journal()
    add(journal, journals.read(), NOW)
    add(journal, journals.unmatched_order(journals.foreign()), NOW)


def _drop(key: str) -> Callable[[World], None]:
    def drop(world: World) -> None:
        world.paper.blobs.pop(key)
        world.paper._keys = sorted(world.paper.blobs)

    return drop


LATE = NOW + timedelta(days=1)
# When the host's timer starts the run of the session, 09:00 in New York.
RUN_AT = datetime(2026, 12, 29, 14, 0, tzinfo=UTC)
# Each refusal alone: what is wrong, and every line it refuses by.
ALONE: dict[str, tuple[Callable[[World], object], tuple[str, ...]]] = {
    "main holds no registration": (_no_registration, ("main holds no registration chan-1",)),
    "main declares its end": (_end_file, ("main declares the end of chan-1 already",)),
    "the release holds none": (_not_in_release, ("holds no copy of chan-1 equal to main's",)),
    "the release holds another": (_release_differs, ("holds no copy of chan-1 equal to main's",)),
    "the session has passed": (
        lambda w: setattr(w, "now", LATE),
        ("the run of 2026-12-29 has started or was due to",),
    ),
    "the session has just opened": (
        lambda w: setattr(w, "now", datetime(2026, 12, 29, 14, 30, tzinfo=UTC)),
        ("the run of 2026-12-29 has started or was due to",),
    ),
    "its run was due and stored no start": (
        lambda w: setattr(w, "now", RUN_AT), ("the run of 2026-12-29 has started or was due to",),
    ),
    "the session is not the next": (
        lambda w: w.register("main", RELEASE, opens_on=date(2026, 12, 30)),
        ("it opens on 2026-12-30, and the next session is 2026-12-29",),
    ),
    "the session before is under way": (
        lambda w: setattr(w, "now", datetime(2026, 12, 28, 20, 59, tzinfo=UTC)),
        ("the session of 2026-12-28 has not closed",),
    ),
    "its run has started": (_start, ("starts/boot1", )),
    "the account does not run it": (
        _unlisted, ("paper1 runs drill_rest in paper's release, and not chan_bollinger",),
    ),
    "switched off": (
        lambda w: put(w.paper, off_switch_key(PAPER, CHAN), b"{}"),
        ("chan_bollinger is switched off",),
    ),
    "the kill switch": (
        lambda w: put(w.paper, kill_switch_key(PAPER), b"{}"),
        ("the kill switch: it is pulled",),
    ),
    "the loss stop": (
        lambda w: put(w.paper, loss_stop_key(PAPER), b"{}"),
        ("the loss stop: it reads as",),
    ),
    "an account halt": (_account_halt, ("execution-book_differs-",)),
    "a strategy halt": (_strategy_halt, ("chan_bollinger/supervisor-unclean_stop-",)),
    "a halt whose name is no firing's": (
        lambda w: put(w.paper, f"accounts/{PAPER}/halts/{CHAN}/by-hand.json", b"{}"),
        ("by-hand.json holds",),
    ),
    "an unmatched order": (
        _unmatched, ("3 holds: ", "the strategy's positions and orders: journal paper1"),
    ),
    "a position": (
        _position, ("chan_bollinger holds a position in GLD",),
    ),
    "a working order": (_working, ("chan_bollinger has 1 working orders",)),
    "another sample in the journal": (
        _another_sample, ("entry 2 opened the sample other-1, which has not ended",),
    ),
    "a sample of a file main does not hold": (
        lambda w: _ended_sample(w, "a" * 64),
        ("entry 2 opened the sample other-1, and main holds no registration of that name",),
    ),
    "a sample main holds with other bytes": (
        lambda w: (_other_registered(w), _ended_sample(w, "a" * 64)),
        ("entry 2 opened the sample other-1, and main holds no registration of that name",),
    ),
    "another sample's record": (
        _others_record, ("--registration other-1 --reason <why>` closes it",),
    ),
    "it was closed": (
        lambda w: put(w.paper, ENDED_KEY, b"{}"),
        ("the sample chan-1 counts as open", f"{ENDED_KEY} is stored, so chan-1 was closed"),
    ),
    "the decision path moved": (_path_moved, ("paper's release has the decision path",)),
    "the signal's code moved": (_signal_moved, ("paper's release has the decision path",)),
    "a placeholder cost": (_placeholder, ("cost terms are placeholders or missing for GLD",)),
    "no cost of a leg": (_no_costs, ("cost terms are placeholders or missing for USO",)),
    "no drill": (_no_drill, ("the monitoring route: no drill", "the forwarder route: no drill")),
    "an acceptance missing": (
        lambda w: w.register(
            "main", RELEASE, accepted_gaps=[{"gap": one, "accepted": COMMENT} for one in LIVE_GAPS]
        ),
        ("the registration links no acceptance of the gap 'frozen quote'",),
    ),
    "a release that reads no opening": (
        lambda w: setattr(w.hub, "reads", False), ("which does not read sample_opened",),
    ),
    "no hard caps": (_drop(caps_key(PAPER)), ("the hard caps: accounts/paper1/caps.json",)),
}  # fmt: skip


@pytest.mark.parametrize("case", ALONE)
def test_1_each_refusal_alone_by_its_line(case: str, world: World) -> None:
    broken, said = ALONE[case]
    broken(world)
    before = dict(world.paper.blobs)
    code, out, err = world.open()
    found = refusals(out)
    assert code == ithildin.REFUSED and world.paper.blobs == before
    assert len(found) == len(said), found
    for line, words in zip(found, said, strict=True):
        assert words in line
    assert f"{len(said)} of the answers above refuse the opening of chan-1. This run wrote" in err


@pytest.mark.parametrize(
    ("case", "command"),
    [
        ("switched off", "`ithildin strategy on` ends that. Run it just before the opening"),
        ("the kill switch", "`ithildin switch clear` ends a pull"),
        ("the loss stop", "`ithildin stop clear` clears a firing"),
        ("a position", "`ithildin strategy off` keeps it so"),
    ],
)
def test_a_refusal_names_the_command_that_goes_with_it(
    case: str, command: str, world: World
) -> None:
    ALONE[case][0](world)
    (line,) = refusals(world.open("--check")[1])
    assert command in line


def test_a_withdrawal_after_a_missed_session_says_whether_the_sample_opened(world: World) -> None:
    """docs/what-a-person-runs.md's `#### When the session was missed` reads these lines."""

    def last_line() -> str:
        _, out, err = world.withdraw()
        return (out + err).splitlines()[-1]

    world.now = LATE
    assert "no opening of chan-1 was begun" in last_line()
    _begun(world)
    assert "an opening of chan-1 was begun" in world.open("--check")[1]
    assert "withdrew the opening of chan-1" in last_line()
    assert "chan-1 was withdrawn" in last_line()
    del world.paper.blobs[ENDED_KEY]
    add(world.journal(), _entry(NAME))
    assert "entry 2 opened the sample chan-1" in last_line()
    assert "nothing to do: entry 2 opened the sample chan-1" in world.open("--check")[1]


@pytest.mark.parametrize("begun", [False, True])
def test_a_check_with_no_main_to_read_still_says_whether_an_opening_was_begun(
    begun: bool, world: World
) -> None:
    if begun:
        _begun(world)
    del world.hub.trees["main"]
    out = world.open("--check")[1]
    assert ("note: an opening of chan-1 was begun" in out) == begun
    assert ("holds: no opening of chan-1 was begun" in out) != begun


def test_a_check_that_cannot_read_the_opening_names_no_case(world: World) -> None:
    put(world.paper, OPENED_KEY, b"{")
    code, out, _ = world.open("--check")
    assert code == ithildin.REFUSED and "opening of chan-1 was begun" not in out


def test_a_sample_the_journal_opened_is_never_one_to_withdraw(world: World) -> None:
    _another_sample(world)
    _others_record(world)
    out = world.open("--check")[1]
    assert "the sample other-1 counts as open" in out and "sample withdraw" not in out


@pytest.mark.parametrize("at", [datetime(2026, 12, 28, 21, 0, tzinfo=UTC), RUN_AT - SECOND])
def test_an_opening_may_come_from_the_close_before_until_its_run_is_due(
    at: datetime, world: World
) -> None:
    world.now = at
    assert world.open()[0] == ithildin.DONE


def test_the_window_ends_when_the_hosts_timer_starts_the_run() -> None:
    assert samples._RUN_STARTS == SESSION_TIMER


def test_no_line_holds_the_account_number_of_the_login(world: World) -> None:
    out = world.open()[1] + world.open()[1]
    assert "assumed-role/owner/session" in out and "000000000000" not in out


@pytest.mark.parametrize(
    "file",
    [
        "core/decision_path.py", "core/drills.py", "core/page_routes.py", "core/registration.py",
        "core/retiring.py", "core/samples.py", "runtime/ithildin/samples.py",
        "core/bundle.py", "core/model_code.py", "core/names.py", "core/plan.py",
        "core/sessions.py", "core/strategy.py", "core/strategy_source.py", "core/stress.py",
        "runtime/ithildin/approving.py",
    ],
)  # fmt: skip
def test_1_a_checkout_that_is_not_the_releases_names_the_commit_to_run_from(
    file: str, world: World
) -> None:
    _rules_differ(world, file)
    code, out, _ = world.open("--check")
    assert code == ithildin.REFUSED
    assert f"this checkout's {file} is not the release's" in refusals(out)[0]
    assert f"Run the command from a checkout of commit {RELEASE}" in refusals(out)[0]
    # Without the release, no change to a route can be seen, so both routes refuse as well.
    assert len(refusals(out)) == 3


def test_1_what_reads_a_bundle_is_among_the_files_held_to_the_releases() -> None:
    """All but the halt's class and the account table, which a pinned bundle holds with `core`."""
    held = set()
    for name in ("bundle", "strategy_source"):
        tree = ast.parse((ROOT / PACKAGE / f"core/{name}.py").read_bytes())
        held |= {
            f"core/{one.module}.py"
            for one in tree.body
            if isinstance(one, ast.ImportFrom) and one.level
        }
    assert held - set(samples._RULES) == {"core/accounts.py", "core/halt.py"}


def test_1_every_refusal_is_said_in_one_run(world: World) -> None:
    world.register(
        "main", RELEASE, opens_on=date(2026, 12, 30), decision_path="a" * 64, accepted_gaps=[]
    )
    _unlisted(world)
    _strategy_halt(world)
    _account_halt(world)
    _working(world)
    _another_sample(world)
    _others_record(world)
    _no_drill(world)
    for key in (kill_switch_key(PAPER), loss_stop_key(PAPER), off_switch_key(PAPER, CHAN)):
        put(world.paper, key, b"{}")
    _drop(caps_key(PAPER))(world)
    world.hub.reads = False
    code, out, err = world.open()
    found = refusals(out)
    for words in (
        "it opens on 2026-12-30",
        "paper1 runs drill_rest",
        "no acceptance of the gap",
        "it is pulled",
        "it reads as",
        "execution-book_differs-",
        "supervisor-unclean_stop-",
        "the sample other-1 counts as open",
        "opened the sample other-1",
        "is switched off",
        "working orders",
        "which does not read sample_opened",
        "the monitoring route",
        "the forwarder route",
        "the hard caps",
        "has the decision path",
    ):
        assert sum(words in line for line in found) == 1, (words, found)
    assert code == ithildin.REFUSED and f"{len(found)} of the answers" in err
    assert OPENED_KEY not in world.paper.blobs


@pytest.mark.parametrize(
    ("key", "words"),
    [
        (release_pin_key(), "the release paper takes next"),
        (kill_switch_key(PAPER), "the kill switch"),
        (loss_stop_key(PAPER), "the loss stop"),
        (off_switch_key(PAPER, CHAN), "the strategy's switch"),
        (caps_key(PAPER), "the hard caps"),
        (f"accounts/{PAPER}/halts/", "the halts"),
        (f"accounts/{PAPER}/samples/", "the samples could not be listed"),
        (OPENED_KEY, "the open samples"),
        (ENDED_KEY, "the open samples"),
        (f"runs/paper/{DAY}/starts/", "the session it opens on"),
        ("drills/claim-wait-long/", "the forwarder route"),
        ("drills/push-topic/", "paper's own push topic"),
    ],
)
def test_1_an_answer_that_cannot_be_read_is_a_refusal(key: str, words: str, world: World) -> None:
    class Down(Memory):
        def _fail(self, asked: str) -> None:
            if asked == key:
                raise StoreUnavailable(asked, "503 SlowDown")

        def get(self, asked: str) -> bytes:
            self._fail(asked)
            return super().get(asked)

        def head(self, asked: str):
            self._fail(asked)
            return super().head(asked)

        def list(self, prefix: str, after: str | None) -> list[str]:
            self._fail(prefix)
            return super().list(prefix, after)

    world.paper, world.shadow = Down(world.paper.blobs), Down(world.shadow.blobs)
    code, out, _ = world.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in world.paper.blobs
    assert any(words in line for line in refusals(out)), refusals(out)
    assert ("no opening of chan-1 was begun" in out) == (key not in (OPENED_KEY, ENDED_KEY))


def test_1_a_github_that_does_not_answer_is_a_refusal(world: World) -> None:
    del world.hub.trees["main"]
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    assert refusals(out) == [
        "refuses: main's files: GitHub gave no archive of the repository at main"
    ]


# The third name starts with the strategy's own.
@pytest.mark.parametrize("halted", ["other", CHAN, f"{CHAN}2"])
def test_another_strategys_halt_and_a_retirement_refuse_nothing(halted: str, world: World) -> None:
    _strategy_halt(world, "retired" if halted == CHAN else "unclean_stop", halted)
    code, out, _ = world.open()
    assert code == ithildin.DONE and refusals(out) == []


def test_a_halt_whose_cause_only_starts_like_a_retirement_still_refuses(world: World) -> None:
    _strategy_halt(world, "retired_early", CHAN)
    code, out, _ = world.open()
    assert code == ithildin.REFUSED and "retired_early" in "".join(refusals(out))


def test_3_a_registration_said_never_to_have_opened_that_did_refuses(world: World) -> None:
    _ended_sample(world)
    _end_file(world, "other-1")
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    (line,) = refusals(out)
    assert "main says the registration other-1 never opened, and entry 2 opened it" in line


# What a pass could be cited for.


def test_a_missing_live_acceptance_is_said_and_refuses_nothing(world: World) -> None:
    gaps = [{"gap": one, "accepted": COMMENT} for one in (*PAPER_GAPS, "a gap nobody listed")]
    world.register("main", RELEASE, accepted_gaps=gaps)
    code, out, _ = world.open("--check")
    assert code == ithildin.DONE
    said = [line for line in out.splitlines() if "could not be cited for the Live step" in line]
    assert len(said) == len(LIVE_GAPS) and all(line.startswith("note: ") for line in said)
    assert "the accepted gap 'a gap nobody listed' is on no list" in out


def test_with_every_acceptance_linked_a_pass_could_be_cited(world: World) -> None:
    _, out, _ = world.open("--check")
    assert "so a pass could be cited for it once the charter's other conditions hold" in out
    assert "could not be cited" not in out


# The alarms an opening needs.


def _alarms(monkeypatch: pytest.MonkeyPatch, *alarms: OpeningAlarm) -> None:
    monkeypatch.setattr(samples, "OPENING_ALARMS", alarms)


def test_an_alarm_not_built_refuses_and_names_its_issue(world: World, monkeypatch) -> None:
    _alarms(monkeypatch, OpeningAlarm("A thing went wrong", waits_on=7), OpeningAlarm("Another"))
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    assert refusals(out) == [
        "refuses: the alarm 'A thing went wrong' is not built, which issue #7 does"
    ]


def test_the_alarms_this_release_holds_refuse_by_the_issues_they_wait_on(
    world: World, monkeypatch
) -> None:
    _alarms(monkeypatch, *OPENING_ALARMS)
    _, out, _ = world.open("--check")
    waits = [one for one in OPENING_ALARMS if one.waits_on is not None]
    assert refusals(out) == [
        f"refuses: the alarm {one.row!r} is not built, which issue #{one.waits_on} does"
        for one in waits
    ]


def test_an_assumed_cost_term_is_said_and_refuses_nothing(world: World) -> None:
    code, out, _ = world.open("--check")
    assert code == ithildin.DONE
    said = [line for line in out.splitlines() if "is assumed, and no fill has measured it" in line]
    assert said == [
        f"note: a cost term of {one} is assumed, and no fill has measured it"
        for one in ("GLD", "USO")
    ]


def test_an_alarm_held_by_tests_alone_passes_every_opening(world: World, monkeypatch) -> None:
    _alarms(monkeypatch, OpeningAlarm("A close", tests_alone="tests/test_close_past_stop.py"))
    _ended_sample(world)
    code, out, _ = world.open("--check")
    assert code == ithildin.DONE
    assert "no drill can fire the alarm 'A close'. tests/test_close_past_stop.py does" in out


# The drills and their routes.

LATER = DRILL_AT + timedelta(days=1)


@pytest.mark.parametrize(
    ("how", "words"),
    [
        ({"held": False}, "the outcome did not hold and the push arrived"),
        ({"push": False}, "the outcome held and the push did not arrive"),
        ({"push": None}, "the outcome held and the push did not arrive"),
        ({"at": NOW + timedelta(seconds=1)}, "is dated after now"),
        ({"environment": "paper"}, "another drill's or another environment's"),
        ({"digest": "sha256:" + "e" * 64}, "neither a deploy record nor a promotion record"),
    ],
)
def test_2_the_newest_record_of_a_route_decides(how: dict, words: str, world: World) -> None:
    """A record corrected to failed is a newer one, since no record is ever written over."""
    at = how.pop("at", LATER)
    world.drill(at=at, **how)
    code, out, _ = world.open()
    assert code == ithildin.REFUSED and len(refusals(out)) == 2
    assert all(words in line for line in refusals(out))
    if at == LATER:
        # A pass recorded after it stands again.
        world.drill(at=LATER + timedelta(days=1))
        assert world.open()[0] == ithildin.DONE


@pytest.mark.parametrize("newer", ["stored-halt", "claim-wait-long"])
def test_2_the_newest_record_decides_whichever_drill_of_the_route_it_is(
    newer: str, world: World
) -> None:
    """Monitoring's route has two drills, and an older pass of another one covers nothing."""
    _no_drill(world)
    older = "claim-wait-long" if newer == "stored-halt" else "stored-halt"
    world.drill("switch-cancel-late")
    world.drill(older, LATER)
    world.drill(newer, LATER + SECOND, held=False)
    code, out, _ = world.open("--check")
    assert code == ithildin.REFUSED
    (line,) = [one for one in refusals(out) if "the monitoring route" in one]
    assert f"its newest drill, {newer} of" in line and "did not pass" in line
    world.drill(older, LATER + 2 * SECOND)
    assert world.open("--check")[0] == (
        ithildin.DONE if newer == "stored-halt" else ithildin.REFUSED
    )
    world.drill("claim-wait-long", LATER + 3 * SECOND)
    assert world.open("--check")[0] == ithildin.DONE


def test_2_a_drill_recorded_at_the_moment_of_the_opening_counts(world: World) -> None:
    world.drill(at=NOW)
    assert world.open()[0] == ithildin.DONE


def test_2_a_drill_of_one_route_says_nothing_of_the_other(world: World) -> None:
    _no_drill(world)
    world.drill("stored-halt")
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    (line,) = refusals(out)
    assert "the forwarder route: no drill" in line and "switch-cancel-late" in line


def test_2_papers_own_topic_counts_for_31_days(world: World) -> None:
    _drop(drill_record_key("push-topic", DRILL_AT))(world)
    world.topic(NOW - timedelta(days=31, seconds=1))
    code, out, _ = world.open("--check")
    assert code == ithildin.REFUSED
    (line,) = refusals(out)
    assert "is older than 31 days. Run the drill push-topic on paper" in line
    world.topic(NOW - timedelta(days=31))
    assert world.open("--check")[0] == ithildin.DONE


def test_2_papers_own_topic_needs_a_drill_that_passed_and_no_release_ends_it(world: World) -> None:
    # Its release counts for nothing, since no release changes the address.
    world.topic(DRILL_AT + timedelta(minutes=1), digest="sha256:" + "e" * 64)
    assert world.open("--check")[0] == ithildin.DONE
    world.topic(LATER, push=False)
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    (line,) = refusals(out)
    assert "paper's own push topic: its newest drill, push-topic of" in line
    assert "the push did not arrive. Run the drill push-topic on paper" in line
    for key in [key for key in world.paper.blobs if key.startswith("drills/")]:
        _drop(key)(world)
    # Shadow's drill of its own topic shows another address.
    world.drill("push-topic")
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    assert "no drill has shown a push on paper's own topic" in refusals(out)[0]


def test_2_a_record_this_checkout_cannot_read_is_a_refusal(world: World) -> None:
    put(world.shadow, drill_record_key("claim-wait-long", LATER), b"{}")
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    assert all("is not one this checkout reads" in line for line in refusals(out))


CHANGES: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "how a page is posted": (
        f"{PACKAGE}/adapters/ntfy.py", "def https_post(", "def https_post(_extra, ",
        ("monitoring", "forwarder"),
    ),
    "the claim under the run": (
        f"{PACKAGE}/monitoring/pages.py", "class Pages", "class Pages(object)", ("monitoring",),
    ),
    "monitoring's unit": (
        "host/shadow/systemd/ithildin-monitoring@.service", "RestartSec=15s", "RestartSec=16s",
        ("monitoring",),
    ),
    "a comment in a unit": (
        "host/shadow/systemd/ithildin-forwarder.service", "RestartSec=15s",
        "# Waits before a restart.\nRestartSec=15s", ("forwarder",),
    ),
    "the forwarder's unit": (
        "host/shadow/systemd/ithildin-forwarder.service", "RestartSec=15s", "RestartSec=16s",
        ("forwarder",),
    ),
    "how long the journal keeps a line": (
        "host/shadow/journald.conf.d/ithildin.conf", "[Journal]", "[Journal]\nMaxRetentionSec=1h",
        ("forwarder",),
    ),
    "how the host writes the address": (
        "host/ithildin_provision.py", "def write_settings(", "def write_settings(_extra, ",
        ("monitoring", "forwarder"),
    ),
}  # fmt: skip


@pytest.mark.parametrize("change", CHANGES)
def test_3_a_route_changed_after_the_drill_refuses_and_one_changed_by_it_does_not(
    change: str, world: World
) -> None:
    """The commit before the drill's release and the drill's own both hold the change."""
    file, old, new, routes = CHANGES[change]
    # Changed at or before the drill's commit: the release holds the same.
    before = world.copy(DRILLED, RELEASE, "main")
    _edit(before / file, old, new)
    assert world.open("--check")[0] == ithildin.DONE
    # Changed one commit after it.
    after = world.copy(RELEASE)
    _edit(after / file, new, old)
    code, out, _ = world.open("--check")
    assert code == ithildin.REFUSED
    assert [line.split()[2] for line in refusals(out)] == list(routes)
    assert all("it changed since the drill claim-wait-long" in line for line in refusals(out))
    assert all("Run one of these drills on shadow" in line for line in refusals(out))


def test_3_a_comment_or_code_outside_the_route_asks_for_no_drill(world: World) -> None:
    root = world.copy(RELEASE)
    ntfy = root / PACKAGE / "adapters/ntfy.py"
    _edit(ntfy, "def https_post(", "# a comment\ndef https_post(")
    _edit(ntfy, "def https_ping(", "def https_ping(_extra, ")
    assert world.open("--check")[0] == ithildin.DONE


def test_3_a_permission_the_page_posts_under_is_part_of_its_route(world: World) -> None:
    root = world.copy(RELEASE)
    path = root / "infra/modules/bootstrap/tests/policies/paper/monitoring.json"
    policy = json.loads(path.read_text(encoding="utf-8"))
    (mine,) = [s for s in policy["Statement"] if s.get("Sid") == "CreateItsStagesBlobsAndPages"]
    mine["Condition"] = {"Bool": {"aws:SecureTransport": "true"}}
    path.write_text(json.dumps(policy))
    code, out, _ = world.open()
    assert code == ithildin.REFUSED
    (line,) = refusals(out)
    assert "the permission CreateItsStagesBlobsAndPages of monitoring" in line


def test_3_a_refusal_added_to_the_pages_policy_is_part_of_its_route(world: World) -> None:
    root = world.copy(RELEASE)
    path = root / "infra/modules/bootstrap/tests/policies/paper/monitoring.json"
    policy = json.loads(path.read_text(encoding="utf-8"))
    policy["Statement"].append({"Effect": "Deny", "Action": "s3:PutObject", "Resource": "*"})
    path.write_text(json.dumps(policy))
    (line,) = refusals(world.open()[1])
    assert "the monitoring route: it changed since" in line
    assert "what monitoring is refused" in line


# One opening, written once.


def test_4_a_kill_between_the_two_writes_is_finished_by_a_second_run(
    world: World, monkeypatch
) -> None:
    def dies(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(Journal, "record", dies)
        with pytest.raises(KeyboardInterrupt):
            world.open()
    first = world.paper.blobs[OPENED_KEY]
    assert world.opened() == [] and len(open_samples(world.paper, PAPER)) == 1
    world.now += timedelta(hours=1)
    code, out, _ = world.open()
    assert code == ithildin.DONE and "so this run finishes that opening" in out
    assert world.paper.blobs[OPENED_KEY] == first and len(world.opened()) == 1
    before = dict(world.paper.blobs)
    code, out, _ = world.open()
    assert code == ithildin.DONE and world.paper.blobs == before
    assert "nothing to do: entry 2 opened the sample chan-1" in out


def test_4_a_run_after_the_sample_ended_says_so_and_opens_nothing(world: World) -> None:
    world.open()
    add(world.journal(), SampleEndedEntry(2, "retired", "the fall reached its limit"), NOW)
    before = dict(world.paper.blobs)
    code, out, _ = world.open()
    assert code == ithildin.DONE and "and entry 3 ended it" in out
    assert world.paper.blobs == before


def test_4_an_opening_begun_from_another_file_is_never_finished(world: World) -> None:
    record = SampleOpened(1, PAPER, NAME, "b" * 64, NOW, BY)
    put(world.paper, OPENED_KEY, encode(record))
    code, out, _ = world.open()
    assert code == ithildin.REFUSED and world.opened() == []
    assert "was begun from another file than main's" in refusals(out)[0]
    assert "Tell the owner" in refusals(out)[0] and "note: an opening of chan-1" not in out


def _races(
    world: World, monkeypatch, record: object, also: Callable[[], object] | None = None
) -> None:
    """Another writer takes the opening's number first, once, and `also` happens with it."""
    real, raced = Journal.record, []

    def record_(self, view, entry, now):
        if isinstance(entry, SampleOpenedEntry) and not raced:
            raced.append(True)
            made = [record] if not isinstance(record, list) else record
            for one in made:
                add(world.journal("e" * 32), one, NOW)
            if also is not None:
                also()
        return real(self, view, entry, now)

    monkeypatch.setattr(Journal, "record", record_)


def test_4_an_entry_that_came_first_sends_the_accounts_checks_round_again(
    world: World, monkeypatch
) -> None:
    _races(world, monkeypatch, journals.read())
    code, _, err = world.open()
    assert (code, err) == (ithildin.DONE, "") and len(world.opened()) == 1


def test_4_another_runs_opening_of_this_sample_during_the_downloads_is_reported(
    world: World, monkeypatch
) -> None:
    real = Hub.tree

    def writes(self: Hub, ref: str, into: Path) -> Path:
        if ref == DRILLED:
            add(world.journal("e" * 32), _entry(NAME), NOW)
        return real(self, ref, into)

    monkeypatch.setattr(Hub, "tree", writes)
    code, out, err = world.open()
    assert (code, err) == (ithildin.DONE, "") and OPENED_KEY not in world.paper.blobs
    assert "nothing to do: entry 2 opened the sample chan-1" in out


@pytest.mark.parametrize(
    ("moves", "words"),
    [
        (
            lambda w: put(w.paper, release_pin_key(), json.dumps({"digest": SHOWN}).encode()),
            "paper's pin moved while this command ran",
        ),
        (
            lambda w: put(w.paper, caps_key(PAPER), CAPS + b"\n"),
            "the hard caps changed while this command ran",
        ),
        (lambda w: put(w.paper, caps_key(PAPER), b"{}"), "the caps blob's format is None, not 1"),
        (lambda w: setattr(w, "now", RUN_AT), "the run of 2026-12-29 has started or was due to"),
    ],
    ids=["the pin", "the caps", "caps that cannot be read", "the time"],
)
def test_4_an_entry_that_came_first_sends_every_last_check_round_again(
    moves: Callable[[World], object], words: str, world: World, monkeypatch
) -> None:
    _races(world, monkeypatch, journals.read(), lambda: moves(world))
    code, _, err = world.open()
    assert code == ithildin.REFUSED and world.opened() == []
    assert words in err and "sample withdraw" in err


def test_4_a_read_nothing_answered_after_the_record_says_to_run_it_again(
    world: World, monkeypatch
) -> None:
    real = samples._in_time

    def times(*given: object) -> None:
        if OPENED_KEY in world.paper.blobs:
            raise Unreachable("the starts could not be listed")
        real(*given)

    monkeypatch.setattr(samples, "_in_time", times)
    code, _, err = world.open()
    assert code == ithildin.UNREACHABLE and world.opened() == []
    assert "which finishes it" in err
    monkeypatch.setattr(samples, "_in_time", real)
    assert world.open()[0] == ithildin.DONE


def test_4_an_entry_that_came_first_and_holds_the_account_refuses(
    world: World, monkeypatch
) -> None:
    _races(world, monkeypatch, [journals.read(), journals.unmatched_order(journals.foreign())])
    code, _, err = world.open()
    assert code == ithildin.REFUSED and world.opened() == []
    assert "another writer's entry came first" in err and "sample withdraw" in err


def test_4_two_runs_at_once_open_one_sample(world: World, monkeypatch) -> None:
    _races(world, monkeypatch, _entry(NAME))
    code, out, _ = world.open()
    assert code == ithildin.DONE and "nothing to do: entry 2 opened the sample" in out
    assert len(world.opened()) == 1


def test_4_no_opening_is_journaled_once_its_session_starts(world: World, monkeypatch) -> None:
    real = samples._write

    def slow(*given: object) -> None:
        real(*given)
        world.now = datetime(2026, 12, 29, 14, 30, tzinfo=UTC)

    monkeypatch.setattr(samples, "_write", slow)
    code, _, err = world.open()
    assert code == ithildin.REFUSED and world.opened() == []
    assert "the run of 2026-12-29 has started or was due to" in err
    # The record stands with no entry and no run can finish it, so the line says what closes it.
    assert OPENED_KEY in world.paper.blobs and "which finishes it" not in err
    assert "`ithildin sample withdraw --registration chan-1 --reason <why>`" in err


def test_4_answers_that_took_until_the_run_was_due_store_nothing(world: World, monkeypatch) -> None:
    real = samples._account

    def slow(*given: object) -> None:
        real(*given)
        world.now = RUN_AT

    monkeypatch.setattr(samples, "_account", slow)
    before = dict(world.paper.blobs)
    code, _, err = world.open()
    assert code == ithildin.REFUSED and world.paper.blobs == before
    assert "the run of 2026-12-29 has started or was due to" in err


def test_4_a_stop_pulled_while_the_files_download_refuses(world: World, monkeypatch) -> None:
    real = Hub.tree

    def pulls(self: Hub, ref: str, into: Path) -> Path:
        # The drill's commit is the last that is fetched.
        if ref == DRILLED:
            put(world.paper, kill_switch_key(PAPER), b"{}")
        return real(self, ref, into)

    monkeypatch.setattr(Hub, "tree", pulls)
    code, out, _ = world.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in world.paper.blobs
    assert ["the kill switch: it is pulled" in line for line in refusals(out)] == [True]


def test_4_an_entry_written_while_the_files_download_is_seen_before_any_write(
    world: World, monkeypatch
) -> None:
    real, sha = Hub.tree, _other_registered(world)

    def writes(self: Hub, ref: str, into: Path) -> Path:
        if ref == DRILLED:
            add(world.journal("e" * 32), _entry("other-1", sha), NOW)
        return real(self, ref, into)

    monkeypatch.setattr(Hub, "tree", writes)
    code, out, _ = world.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in world.paper.blobs
    (line,) = refusals(out)
    assert "entry 2 opened the sample other-1, which has not ended" in line


def test_4_a_journal_that_stops_answering_after_the_record_says_what_is_left(
    world: World, monkeypatch
) -> None:
    _races(world, monkeypatch, journals.read())
    real = samples._view

    def view(journal: Journal):
        if OPENED_KEY in world.paper.blobs:
            raise Unreachable("the journal could not be read")
        return real(journal)

    monkeypatch.setattr(samples, "_view", view)
    code, _, err = world.open()
    assert code == ithildin.UNREACHABLE and world.opened() == []
    assert "the journal could not be read. The record of the opening may stand" in err


def test_4_a_release_that_reached_paper_during_the_run_stops_the_opening(
    world: World, monkeypatch
) -> None:
    real = samples._write

    def promoted(*given: object) -> None:
        put(world.paper, release_pin_key(), json.dumps({"digest": SHOWN}).encode())
        real(*given)

    monkeypatch.setattr(samples, "_write", promoted)
    code, _, err = world.open()
    assert code == ithildin.REFUSED and world.opened() == []
    assert "paper's pin moved while this command ran" in err and "sample withdraw" in err


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("answer", ["503 SlowDown", "403 AccessDenied"])
@pytest.mark.parametrize("which", ["the record", "the entry"])
def test_4_a_write_whose_answer_was_lost_is_finished_by_a_second_run(
    which: str, answer: str, stored: bool, world: World
) -> None:
    class Lossy(Memory):
        lost = False

        def create(self, key: str, data: bytes, sha256: str) -> str:
            mine = key == OPENED_KEY if which == "the record" else key.startswith("journal/")
            if self.lost or not mine:
                return super().create(key, data, sha256)
            self.lost = True
            if stored:
                super().create(key, data, sha256)
            raise StoreUnavailable(key, answer)

    world.paper = Lossy(world.paper.blobs)
    code, _, err = world.open()
    assert world.paper.lost
    if which == "the entry" and stored:
        # The journal reads the number back after a lost answer, so the first run may finish.
        assert len(world.opened()) == 1
    else:
        assert code in (ithildin.REFUSED, ithildin.UNREACHABLE) and world.opened() == []
        assert "--registration chan-1` again" in err or "was not stored" in err
    assert world.open()[0] == ithildin.DONE and len(world.opened()) == 1
    assert [one.registration for one in open_samples(world.paper, PAPER)] == [NAME]


# An opening that can no longer be journaled.


def _begun(world: World) -> None:
    data = (world.hub.trees["main"] / FILES / f"{NAME}.toml").read_bytes()
    record = SampleOpened(1, PAPER, NAME, hashlib.sha256(data).hexdigest(), NOW, BY)
    put(world.paper, OPENED_KEY, encode(record))


def test_a_withdrawal_closes_an_opening_no_entry_followed(world: World) -> None:
    _begun(world)
    world.now = datetime(2026, 12, 29, 21, 0, tzinfo=UTC)
    code, out, err = world.withdraw()
    assert (code, err) == (ithildin.DONE, "") and "withdrew the opening of chan-1" in out
    stored = decode(world.paper.blobs[ENDED_KEY], SampleNeverOpened)
    assert (stored.through, stored.at, stored.reason) == (1, world.now, "a crash")
    assert open_samples(world.paper, PAPER) == ()
    before = dict(world.paper.blobs)
    code, out, _ = world.withdraw()
    assert code == ithildin.DONE and "nothing to do" in out and world.paper.blobs == before
    # A clock that ran a day fast could withdraw it before its session, which opens it no more.
    world.now = NOW
    code, out, _ = world.open()
    assert code == ithildin.REFUSED and world.paper.blobs == before
    assert f"{ENDED_KEY} is stored, so chan-1 was closed and can open no more" in refusals(out)[0]


def test_an_opening_begun_says_what_finishes_it_and_what_closes_it(world: World) -> None:
    _begun(world)
    code, out, _ = world.open("--check")
    assert code == ithildin.DONE
    assert "an opening of chan-1 was begun at 2026-12-28T22:00Z and has no entry" in out
    assert "`ithildin sample withdraw --registration chan-1 --reason <why>` closes it" in out


def _journaled(world: World) -> None:
    _begun(world)
    add(world.journal(), _entry(NAME), NOW)


def _journaled_with_its_record_lost(world: World) -> None:
    _journaled(world)
    del world.paper.blobs[OPENED_KEY]


def _ended_otherwise(world: World) -> None:
    _begun(world)
    put(world.paper, ENDED_KEY, b"{}")


def _another_file(world: World) -> None:
    put(world.paper, OPENED_KEY, encode(SampleOpened(1, PAPER, NAME, "b" * 64, NOW, BY)))


@pytest.mark.parametrize(
    ("before", "at", "words"),
    [
        (lambda w: None, LATE, "so no opening of chan-1 was begun on paper1"),
        (
            _begun,
            NOW,
            "the session of 2026-12-29 has not closed. Run this again after the close. Until "
            "09:00 New York time that day, `ithildin sample open --registration chan-1` finishes",
        ),
        (_begun, datetime(2026, 12, 29, 20, 59, tzinfo=UTC), "has not closed"),
        (_journaled, LATE, "entry 2 opened the sample chan-1"),
        (
            _journaled_with_its_record_lost,
            LATE,
            f"entry 2 opened the sample chan-1, and {OPENED_KEY} is not stored",
        ),
        (
            _ended_otherwise,
            LATE,
            "is stored and is no withdrawal, so the sample chan-1 ended another way",
        ),
        (_another_file, LATE, "names another file than the registration chan-1 on main"),
    ],
)
def test_a_withdrawal_that_would_hide_a_sample_is_refused(
    before: Callable[[World], None], at: datetime, words: str, world: World
) -> None:
    before(world)
    world.now = at
    stood = dict(world.paper.blobs)
    code, _, err = world.withdraw()
    assert code == ithildin.REFUSED and words in err and world.paper.blobs == stood


@pytest.mark.parametrize(
    ("error", "code", "words"),
    [
        (KeyExists(ENDED_KEY, "412"), ithildin.REFUSED, "was stored by another writer just now"),
        (
            StoreUnavailable(ENDED_KEY, "503 SlowDown"),
            ithildin.UNREACHABLE,
            f"{ENDED_KEY} may not have been stored",
        ),
        (
            StoreUnavailable(ENDED_KEY, "403 AccessDenied"),
            ithildin.REFUSED,
            f"{ENDED_KEY} was not stored",
        ),
    ],
)
def test_a_withdrawal_the_store_did_not_take_never_says_it_was_made(
    error: Exception, code: int, words: str, world: World
) -> None:
    class Deaf(Memory):
        def create(self, key: str, data: bytes, sha256: str) -> str:
            raise error

    _begun(world)
    world.now = LATE
    world.paper = Deaf(world.paper.blobs)
    got, out, err = world.withdraw()
    assert got == code and words in err and "withdrew" not in out + err


@pytest.mark.parametrize("name", ["", "Chan", "chan.end", "../chan"])
def test_a_name_that_is_no_registrations_is_refused_before_any_read(
    name: str, world: World
) -> None:
    for command in (world.open, world.withdraw):
        code, _, err = command(name=name)
        assert code == ithildin.REFUSED and "is no registration's name" in err
    assert world.hub.asked == []


def test_a_withdrawal_needs_a_reason(world: World) -> None:
    code, _, err = world.run("sample", "withdraw", "--registration", NAME, "--reason", " ")
    assert code == ithildin.USAGE and "--reason gives no reason" in err


# The check of orders and cancels back to their causes, which the journal's fold makes.

ORDER = planned(1, 3)


@pytest.mark.parametrize(
    ("route", "record", "words"),
    [
        ("none", IntentEntry(3, planned(1, 4)), "is not one entry 3 plans"),
        (
            "Acknowledged",
            cancel(ORDER.client_order_id, cause=40),
            "names entry 40 as its cause, no entry before it",
        ),
        ("Acknowledged", journals.cancelled(ORDER.client_order_id, 7), "which is no cancel of"),
    ],
    ids=["an order no plan holds", "a cancel naming no earlier entry", "no cancel was sent"],
)
def test_5_an_order_or_cancel_with_no_cause_halts_every_reader(
    route: str, record: object, words: str
) -> None:
    journal = started(ORDER)
    for one in journals.route(route, ORDER):
        add(journal, one)
    assert journal.view().book is not None
    add(journal, record)
    for reader in (journal, Journal(journal._store, journals.ACCOUNT, "9" * 32)):
        with pytest.raises(Halt, match=words):
            reader.view()


# The opening beside the retiring check, on what the check itself wrote.


@pytest.fixture
def retired(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> retiring.Sample:
    """`chan-1` opened in October, and retired by the supervisor's check on this world's paper.

    A newer registration, `chan-2`, is on main and in paper's release. The strategy sold what
    it held in the session that retired it, or keeps the share a test's parameter names. As
    `world` says, every alarm reads as built, which a second sample on paper waits for.
    """
    monkeypatch.setattr(retiring, "ACCOUNT", PAPER)
    monkeypatch.setattr(retiring, "opening", lambda: opening(account=PAPER))
    # The switches read this checkout's table, where paper does not run the strategy.
    runs = replace(ithildin.account(PAPER), strategies=(CHAN, "drill_rest"))
    monkeypatch.setattr(ithildin, "account", lambda name: runs)
    folder = tmp_path / "registrations"
    folder.mkdir()
    made = retiring.Sample(folder)
    made.play(retiring.DAYS[0], 1000, 1)
    made.play(retiring.DAYS[1], 1000 - retiring.LIMIT, getattr(request, "param", 0) - 1)
    (end,) = made.ends()
    assert end.cause == "retired" and len(made.halts("retired")) == 1
    for key, data in world.paper.blobs.items():
        if not key.startswith("journal/") and key not in made.store.blobs:
            put(made.store, key, data)
    world.paper = made.store
    world.register("main", RELEASE, name="chan-2")
    root = world.hub.trees["main"]
    shutil.copy(folder / f"{NAME}.toml", root / FILES)
    shutil.copy(root / FILES / "chan-2.toml", folder)
    return made


def _switch(world: World, way: str) -> str:
    code, out, err = world.run(
        "strategy", way, "--account", PAPER, "--strategy", CHAN, "--reason", "a newer sample"
    )
    assert (code, err) == (ithildin.DONE, "")
    return out


def test_a_strategy_the_check_retired_opens_again_only_under_a_newer_registration(
    world: World, retired: retiring.Sample
) -> None:
    code, out, _ = world.open()
    assert code == ithildin.DONE and "nothing to do: entry" in out and "ended it" in out
    _switch(world, "off")
    assert "still sends no order" in _switch(world, "on")
    code, out, err = world.open(name="chan-2")
    assert (code, err, refusals(out)) == (ithildin.DONE, "", [])

    # The halt stands through the opening, and the check ends it at the first session counted.
    assert retired.journal.view().clears == {}
    retired.at = retiring.SESSIONS.session(DAY).close - timedelta(hours=6)
    retired.start(DAY)
    (firing,) = retired.journal.view().clears
    assert firing.startswith(f"{CHAN}/supervisor-retired-")


@pytest.mark.parametrize("retired", [1], indirect=True)
def test_a_retired_strategy_that_kept_its_position_opens_nothing_and_the_line_says_why(
    world: World, retired: retiring.Sample
) -> None:
    code, out, _ = world.open(name="chan-2")
    (said,) = refusals(out)
    assert code == ithildin.REFUSED and f"{CHAN} holds a position in" in said


def test_an_end_the_check_journaled_and_has_not_stored_still_holds_the_next_opening(
    world: World, retired: retiring.Sample
) -> None:
    # A supervisor that dies between the two writes leaves this, and its next pass stores the end.
    del world.paper.blobs[ENDED_KEY]
    world.paper._keys = sorted(world.paper.blobs)
    code, out, _ = world.open(name="chan-2")
    (said,) = refusals(out)
    assert code == ithildin.REFUSED and f"the sample {NAME} counts as open" in said
