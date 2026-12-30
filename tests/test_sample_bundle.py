"""A bundle's sample: whose merge approves it, and whether paper's pins still keep it, for #955.

The world is `tests/test_sample_open.py`'s, with paper's strategies' pin naming a bundle that
runs the public band strategy under a listed id. The repository that approves it is made up, and
every line a run prints is searched for its name.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path

import pytest

from ithildinruntime.core import (
    IMAGE_STRATEGIES,
    LIVE_GAPS,
    OPENING_ALARMS,
    PAPER_GAPS,
    SampleOpened,
    StoreUnavailable,
    StrategySource,
    build_bundle,
    bundle_key,
    bundle_pin_key,
    decision_path_version,
    encode,
    release_pin_key,
    sample_ended_key,
    sample_opened_key,
    sha256_of,
)
from ithildinruntime.journal import SampleEndedEntry, SampleOpenedEntry
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import samples
from ithildinruntime.runtime.ithildin.approving import Approving, approving
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.release_check import GhCli, Refused, Unreachable
from tests.support.bundles import files_of, folder_of, read
from tests.support.journals import BY, CHAN, Memory, add
from tests.test_registration import COMMENT, COMPLETE, toml
from tests.test_sample_open import (
    CAPS,
    DAY,
    FILES,
    LATE,
    NOW,
    PACKAGE,
    PAPER,
    PINNED,
    RELEASE,
    SHOWN,
    Hub,
    World,
    base,  # noqa: F401
    put,
    refusals,
)

BANDS, NAME = "s01", "bands-1"
FILE = f"registrations/{NAME}.toml"
# A made-up repository, in the letters a person may type it with.
KEPT, FOLDER = "Someone/Elsewhere.kept", "strategies"
THEIRS = f"https://github.com/{KEPT}/issues/7#issuecomment-1"
OPENED_KEY, ENDED_KEY = sample_opened_key(PAPER, NAME), sample_ended_key(PAPER, NAME)
UNSET = "no repository is configured whose main approves a bundle"


def path_of(data: bytes, package: Path) -> str:
    source = StrategySource(read(data), package / "strategies")
    return decision_path_version(*source.strategies([BANDS]), package)


def document(path: str, accepted: str = THEIRS, **changes: object) -> dict:
    gaps = [{"gap": gap, "accepted": accepted} for gap in (*PAPER_GAPS, *LIVE_GAPS)]
    sample = {"strategy": BANDS, "opens_on": DAY, "decision_path": path, "accepted_gaps": gaps}
    return {**COMPLETE, **sample, **changes}


@dataclass
class Kept:
    """The approving repository, which holds one folder on its `main` and answers for no commit."""

    root: Path
    asked: list[str] = field(default_factory=list)

    def tree(self, ref: str, into: Path) -> Path:
        assert not any(into.iterdir())
        self.asked.append(ref)
        if ref != "main":
            raise Unreachable("GitHub gave no archive of the repository")
        return self.root


@dataclass
class Pair:
    """Paper's world, the approving repository, and the files its `main` builds a bundle from."""

    world: World
    kept: Kept
    files: dict[str, str]

    def merge(self, **files: str | None) -> bytes:
        """The bundle the approving `main` makes once these files are there, or gone at None."""
        for path, text in files.items():
            if text is None:
                (self.kept.root / FOLDER / path).unlink()
                del self.files[path]
            else:
                self.files[path] = text
        return build_bundle(folder_of(self.kept.root / FOLDER, self.files))

    def pin(self, data: bytes) -> None:
        put(self.world.paper, bundle_key(sha256_of(data)), data)
        put(self.world.paper, bundle_pin_key(), choice(sha256_of(data)))

    def run(self, *argv: str) -> tuple[int, str, str]:
        code, out, err = self.world.run(*argv)
        said = (out + err).lower()
        assert "elsewhere" not in said and "someone" not in said
        return code, out, err

    def open(self, *more: str) -> tuple[int, str, str]:
        return self.run("sample", "open", "--registration", NAME, *more)

    def withdraw(self) -> tuple[int, str, str]:
        return self.run("sample", "withdraw", "--registration", NAME, "--reason", "a crash")

    def verify(self) -> tuple[int, str, str]:
        return self.run("sample", "verify")


def choice(name: str) -> bytes:
    return json.dumps({"strategies": name}).encode()


@pytest.fixture
def pair(base: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Pair:  # noqa: F811
    monkeypatch.setattr(
        samples, "OPENING_ALARMS", tuple(replace(one, waits_on=None) for one in OPENING_ALARMS)
    )
    for name in ("copies", KEPT.replace("/", "-")):
        (tmp_path / name).mkdir()
    # GitHub names an archive's top folder after the owner and the repository.
    kept = Kept(tmp_path / KEPT.replace("/", "-"))
    # The checkout is the release's, whose table and registrations the tests' release edits.
    monkeypatch.setattr(samples, "_HERE", base / PACKAGE)
    world = World(tmp_path / "copies", Hub(base))
    world.approver = lambda: Approving(KEPT, FOLDER, kept)
    made = Pair(world, kept, files_of(CHAN))
    path = path_of(made.merge(), base / PACKAGE)
    made.pin(made.merge(**{FILE: toml(document(path)).decode()}))
    return made


def unset() -> Approving:
    return approving(Path("/nowhere/approving.toml"))


def test_a_bundles_sample_opens_once_the_approving_main_makes_that_bundle(pair: Pair) -> None:
    code, out, err = pair.open()
    assert (code, err, refusals(out)) == (ithildin.DONE, "", [])
    (entry,) = pair.world.opened()
    registered = sha256_of(pair.files[FILE].encode())
    assert (entry.registration, entry.registration_sha256) == (NAME, registered)
    held = read(pair.world.paper.blobs[bundle_key(sha256_of(pair.merge()))])
    package = pair.world.hub.trees[RELEASE] / PACKAGE
    source = StrategySource(held, package / "strategies")
    version = decision_path_version(*source.strategies([BANDS]), package)
    assert (entry.strategy, entry.decision_path) == (BANDS, version)
    assert pair.kept.asked == ["main"]
    for said in (
        "is what the approving repository's main makes, its table included",
        f"{NAME} is on the approving main and in paper's bundle, byte for byte",
        f"{PAPER} runs {BANDS}",
        "links a comment in the approving repository for the gap",
    ):
        assert f"holds: the {said}" in out or said in out, said


def test_a_gap_accepted_in_this_repository_is_linked_in_full(pair: Pair) -> None:
    held = pair.files[FILE].replace(THEIRS, COMMENT)
    pair.pin(pair.merge(**{FILE: held}))
    code, out, _ = pair.open("--check")
    assert code == ithildin.DONE and f"links {COMMENT} for the gap" in out


def test_a_gap_accepted_in_neither_repository_refuses_and_names_none(pair: Pair) -> None:
    held = pair.files[FILE].replace(THEIRS, THEIRS.replace("Elsewhere.kept", "elsewhere.other"))
    pair.pin(pair.merge(**{FILE: held}))
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in pair.world.paper.blobs
    refused = refusals(out)
    assert len(refused) == len({*PAPER_GAPS, *LIVE_GAPS})
    assert all("is in neither this repository nor the approving one" in one for one in refused)
    assert "for the gap" not in "".join(one for one in out.splitlines() if one not in refused)
    assert "a comment is linked for every gap" not in out


def _another_path(pair: Pair) -> dict[str, str]:
    return {FILE: toml(document("a" * 64)).decode()}


def _not_on_paper(pair: Pair) -> dict[str, str]:
    """Paper's account runs another strategy of the bundle's, and live's runs the sampled one."""
    drill = files_of("drill_rest")
    table = pair.files["table.toml"].replace(f"[accounts.{PAPER}]", "[accounts.live1]")
    table += f"\n[accounts.{PAPER}]\ns00 = ['close-20']\n"
    table += '[models.every_other]\nfile = "models/alternate.py"\nclass = "Alternate"\n'
    more = {path: drill[path] for path in ("strategies/s00.toml", "models/alternate.py")}
    return {**more, "table.toml": table}


def _already_ended(pair: Pair) -> dict[str, str]:
    end = {
        "format": 1, "registration": sha256_of(pair.files[FILE].encode()), "cause": "owner_ended",
        "reason": "its model changes", "declared_on": date(2026, 12, 28),
    }  # fmt: skip
    return {f"registrations/{NAME}.end.toml": toml(end).decode()}


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (_another_path, "has the decision path"),
        (_not_on_paper, f"in paper's bundle, and not {BANDS}"),
        (_already_ended, "declares the end of"),
    ],
)
def test_an_approved_bundle_that_does_not_run_the_registered_sample_opens_nothing(
    change: Callable[[Pair], dict[str, str]], said: str, pair: Pair
) -> None:
    pair.pin(pair.merge(**change(pair)))
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in pair.world.paper.blobs
    assert any(said in line for line in refusals(out))


def _unmerged(pair: Pair) -> None:
    pair.merge(**{FILE: None})


def _other_bytes(pair: Pair) -> None:
    pair.merge(**{FILE: pair.files[FILE] + "# a word more\n"})


def _one_time(pair: Pair) -> None:
    """Every file of the bundle stands as paper's bundle holds it, and the table alone moves."""
    before = pair.files["table.toml"]
    held = dict(pair.files)
    after = before.replace(f"[accounts.{PAPER}]\n{BANDS} = ['close-20']", "")
    after = before if after == before else after + f"\n[accounts.{PAPER}]\n{BANDS} = ['close-30']\n"
    assert after != before
    pair.merge(**{"table.toml": after})
    assert {one for one in held if held[one] != pair.files[one]} == {"table.toml"}


NOT_MADE = "is not what the approving repository's main makes"


@pytest.mark.parametrize(
    ("moves", "said"),
    [
        (_unmerged, (NOT_MADE, f"main holds no registration {NAME}")),
        (_other_bytes, (NOT_MADE, f"holds no copy of {NAME} equal to the approving main's")),
        (_one_time, (NOT_MADE,)),
    ],
)
def test_what_the_approving_main_does_not_make_opens_nothing(
    moves: Callable[[Pair], None], said: tuple[str, ...], pair: Pair
) -> None:
    moves(pair)
    before = dict(pair.world.paper.blobs)
    code, out, _ = pair.open()
    found = refusals(out)
    assert code == ithildin.REFUSED and pair.world.paper.blobs == before
    assert len(found) == len(said), found
    for line, words in zip(found, said, strict=True):
        assert words in line


def test_with_no_approving_repository_named_an_opening_refuses_and_says_the_setting(
    pair: Pair,
) -> None:
    pair.world.approver = unset
    before = dict(pair.world.paper.blobs)
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and pair.world.paper.blobs == before
    assert sum(UNSET in line for line in refusals(out)) == 1
    assert "~/.config/ithildin-runtime/approving.toml" in out


def test_an_approving_repository_that_does_not_answer_refuses(pair: Pair) -> None:
    silent = Hub(Path("/nowhere"))
    silent.trees.clear()
    pair.world.approver = lambda: Approving(KEPT, FOLDER, silent)
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in pair.world.paper.blobs
    assert any("the approving repository could not be read" in line for line in refusals(out))


@pytest.mark.parametrize("folder", ["nowhere", "strategies/models"])
def test_a_folder_that_makes_no_bundle_refuses(folder: str, pair: Pair) -> None:
    pair.world.approver = lambda: Approving(KEPT, folder, pair.kept)
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in pair.world.paper.blobs
    assert any("approving repository's main" in line for line in refusals(out)), refusals(out)


@pytest.mark.parametrize(
    ("data", "said"),
    [
        (None, "no strategies' pin is stored"),
        (b"{}", "names neither the image's strategies nor a bundle"),
        (choice("e" * 64), "no bundle is stored at"),
    ],
)
def test_a_strategies_pin_that_names_nothing_stored_opens_and_verifies_nothing(
    data: bytes | None, said: str, pair: Pair
) -> None:
    pair.world.paper.blobs.pop(bundle_pin_key())
    if data is not None:
        put(pair.world.paper, bundle_pin_key(), data)
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in pair.world.paper.blobs
    assert any(said in line for line in refusals(out)), refusals(out)
    opened(pair)
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and said in err and "or halt" in err


def test_a_strategies_pin_nothing_answers_for_opens_nothing(pair: Pair) -> None:
    class Down(Memory):
        def get(self, asked: str) -> bytes:
            if asked == bundle_pin_key():
                raise StoreUnavailable(asked, "503 SlowDown")
            return super().get(asked)

    pair.world.paper = Down(pair.world.paper.blobs)
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in pair.world.paper.blobs
    assert any("the strategies paper takes next" in line for line in refusals(out))
    opened(pair)
    assert pair.verify()[0] == ithildin.UNREACHABLE


@pytest.mark.parametrize("before", ["the record", "the entry"])
@pytest.mark.parametrize("which", ["release", "strategies", "gone"])
def test_a_pin_that_moves_during_the_run_stops_each_write(
    which: str, before: str, pair: Pair, monkeypatch: pytest.MonkeyPatch
) -> None:
    def moves() -> None:
        if which == "release":
            put(pair.world.paper, release_pin_key(), json.dumps({"digest": SHOWN}).encode())
        elif which == "gone":
            pair.world.paper.blobs.pop(bundle_pin_key(), None)
        else:
            put(pair.world.paper, bundle_pin_key(), choice(IMAGE_STRATEGIES))

    name = "_account" if before == "the record" else "_write"
    real = getattr(samples, name)

    def then(*given: object) -> object:
        found = real(*given)
        moves()
        return found

    monkeypatch.setattr(samples, name, then)
    code, _, err = pair.open()
    assert code == ithildin.REFUSED and pair.world.opened() == []
    assert (OPENED_KEY in pair.world.paper.blobs) == (before == "the entry")
    pin = "pin" if which == "release" else "strategies' pin"
    assert f"paper's {pin} moved while this command ran" in err


def test_with_the_image_pinned_a_bundles_registration_is_said_not_to_be_looked_for(
    pair: Pair,
) -> None:
    put(pair.world.paper, bundle_pin_key(), choice(IMAGE_STRATEGIES))
    pair.world.approver = lambda: pytest.fail("the approving repository was asked")
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED
    (line,) = refusals(out)
    assert f"main holds no registration {NAME}" in line
    assert "a registration of a bundle's was not looked for" in line


def _past(pair: Pair, data: bytes) -> None:
    """A sample of the bundle's strategy that opened on the registration in `data` and ended."""
    sha = "a" * 64
    entry = SampleOpenedEntry(
        "bands-0", sha256_of(data), BANDS, sha, date(2026, 12, 7), CAPS, sha256_of(CAPS), BY
    )
    first = add(pair.world.journal(), entry, NOW)
    add(pair.world.journal(), SampleEndedEntry(first, "declared", "the owner's"), NOW)


@pytest.mark.parametrize("held", ["its bytes", "nothing", "no repository"])
def test_a_past_sample_of_a_bundles_is_checked_against_the_approving_main(
    held: str, pair: Pair
) -> None:
    """Even while paper runs the image's, since a sample nobody approved judges the account."""
    data = toml(document("a" * 64, opens_on=date(2026, 12, 7)))
    _past(pair, data)
    if held == "its bytes":
        pair.merge(**{"registrations/bands-0.toml": data.decode()})
    if held == "no repository":
        pair.world.approver = unset
    put(pair.world.paper, bundle_pin_key(), choice(IMAGE_STRATEGIES))
    code, out, _ = pair.run("sample", "open", "--registration", "chan-1", "--check")
    found = refusals(out)
    if held == "its bytes":
        assert (code, found) == (ithildin.DONE, [])
        return
    (line,) = found
    lacks = "opened the sample bands-0, and main holds no registration of that name"
    assert code == ithildin.REFUSED and (lacks if held == "nothing" else UNSET) in line


# An opening no entry followed.


def begun(pair: Pair) -> None:
    record = SampleOpened(1, PAPER, NAME, sha256_of(pair.files[FILE].encode()), NOW, BY)
    put(pair.world.paper, OPENED_KEY, encode(record))


def test_a_bundles_opening_is_withdrawn_by_the_registration_its_main_holds(pair: Pair) -> None:
    begun(pair)
    pair.world.now = LATE
    pair.world.approver, known = unset, pair.world.approver
    before = dict(pair.world.paper.blobs)
    code, _, err = pair.withdraw()
    assert code == ithildin.REFUSED and UNSET in err and pair.world.paper.blobs == before
    pair.world.approver = known
    code, out, err = pair.withdraw()
    assert (code, err) == (ithildin.DONE, "") and ENDED_KEY in pair.world.paper.blobs
    assert "still has to be declared on the approving repository's main as never_opened" in out


def test_an_opening_neither_main_registers_is_not_withdrawn(pair: Pair) -> None:
    begun(pair)
    pair.world.now = LATE
    pair.merge(**{FILE: None})
    code, _, err = pair.withdraw()
    assert code == ithildin.REFUSED and ENDED_KEY not in pair.world.paper.blobs
    assert f"the approving repository's main gives no registration {NAME}" in err


def test_an_opening_whose_file_changed_on_the_approving_main_is_not_withdrawn(pair: Pair) -> None:
    begun(pair)
    pair.world.now = LATE
    pair.merge(**{FILE: pair.files[FILE] + "# a word more\n"})
    code, _, err = pair.withdraw()
    assert code == ithildin.REFUSED and ENDED_KEY not in pair.world.paper.blobs
    assert "names another file than" in err


def test_an_approving_repository_that_gives_no_answer_is_told_apart_from_a_refusal(
    pair: Pair,
) -> None:
    class Silent(Kept):
        def tree(self, ref: str, into: Path) -> Path:
            raise Unreachable("GitHub gave no archive of the repository")

    begun(pair)
    pair.world.now = LATE
    pair.world.approver = lambda: Approving(KEPT, FOLDER, Silent(pair.kept.root))
    code, _, err = pair.withdraw()
    assert code == ithildin.UNREACHABLE and "the approving repository could not be read" in err


def test_an_approving_folder_that_cannot_be_read_is_said_without_its_path(pair: Pair) -> None:
    begun(pair)
    pair.world.now = LATE
    pair.world.approver = lambda: Approving(KEPT, "f" * 300, pair.kept)
    code, _, err = pair.withdraw()
    assert code == ithildin.REFUSED and "could not be read on the approving repository" in err


# Whether paper's pins keep an open sample.


def opened(pair: Pair, path: str | None = None, data: bytes | None = None) -> None:
    """The journal's entry that opens the sample, on the path paper's pair has now or `path`.

    `data` is the registration it opened on, which is the bundle's own unless a test gives one.
    """
    package = pair.world.hub.trees[RELEASE] / PACKAGE
    path = path_of(pair.merge(), package) if path is None else path
    registered = sha256_of(pair.files[FILE].encode() if data is None else data)
    entry = SampleOpenedEntry(NAME, registered, BANDS, path, DAY, CAPS, sha256_of(CAPS), BY)
    add(pair.world.journal(), entry, NOW)


def test_with_no_sample_open_there_is_nothing_to_verify(pair: Pair) -> None:
    code, out, err = pair.verify()
    assert (code, err) == (ithildin.DONE, "") and f"no sample is open on {PAPER}" in out
    assert pair.world.hub.asked == []


def test_a_pair_that_keeps_the_path_says_so_and_writes_nothing(pair: Pair) -> None:
    opened(pair)
    # It asks the approving repository nothing, so it works on a machine that names none.
    pair.world.approver = unset
    before = dict(pair.world.paper.blobs)
    code, out, err = pair.verify()
    assert (code, err) == (ithildin.DONE, "") and pair.world.paper.blobs == before
    assert f"gives {BANDS} the decision path the sample {NAME} opened on" in out
    assert f"with the release {PINNED}, so run this again" in out


def test_a_verify_runs_in_a_session_that_can_only_read(pair: Pair) -> None:
    def writer(place: object) -> Tools:
        raise AssertionError("verify opened a session that can write")

    code = ithildin.main(
        ["sample", "verify"], tools=writer, readers=lambda _: pair.world.tools(pair.world.paper)
    )
    assert code == ithildin.DONE


def test_a_release_that_moves_the_path_is_caught_before_the_session(pair: Pair) -> None:
    """The model is the bundle's and unchanged, and shared code the image holds moved."""
    opened(pair)
    model = pair.world.copy(RELEASE) / PACKAGE / "cost/model.py"
    model.write_bytes(model.read_bytes() + b"MORE = 1\n")
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and f"and the sample {NAME} opened on" in err
    assert "would end that sample for good, or halt" in err and "the release's before 09:00" in err


def test_a_stored_bundle_the_session_would_refuse_is_caught(pair: Pair) -> None:
    opened(pair)
    put(pair.world.paper, bundle_key(sha256_of(pair.merge())), b"{}")
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and "cannot be judged" in err and "or halt" in err


RULES = [
    "alpha/models.py", "core/accounts.py", "core/codec.py", "core/more.py",
    "registrations/.hidden", "registrations/more.toml", "registrations/old/more.toml",
]  # fmt: skip


@pytest.mark.parametrize("file", RULES)
def test_no_sample_opens_on_a_bundle_the_release_could_judge_otherwise(
    file: str, pair: Pair
) -> None:
    rules = pair.world.copy(RELEASE) / PACKAGE / file
    rules.parent.mkdir(exist_ok=True)
    rules.write_bytes((rules.read_bytes() if rules.is_file() else b"") + b"# more\n")
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED and OPENED_KEY not in pair.world.paper.blobs
    assert any(f"this checkout's {file} is not the release's" in one for one in refusals(out))
    unread = [one for one in refusals(out) if "main holds no registration" in one]
    assert all("a registration of a bundle's was not looked for" in one for one in unread)


@pytest.mark.parametrize("file", RULES)
def test_a_release_with_other_rules_is_told_apart_from_one_that_ends_the_sample(
    file: str, pair: Pair
) -> None:
    opened(pair)
    rules = pair.world.copy(RELEASE) / PACKAGE / file
    rules.parent.mkdir(exist_ok=True)
    rules.write_bytes((rules.read_bytes() if rules.is_file() else b"") + b"# more\n")
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and f"this checkout's {file} is not the release's" in err
    assert f"Run the command from a checkout of commit {RELEASE}. A file named here" in err
    assert "end that sample" not in err


def test_a_hidden_file_among_the_rules_is_no_difference(pair: Pair) -> None:
    opened(pair)
    (pair.world.copy(RELEASE) / PACKAGE / "core/.hidden").write_bytes(b"")
    assert pair.verify()[0] == ithildin.DONE


def test_a_registration_neither_main_holds_is_said_without_a_hint(pair: Pair) -> None:
    pair.merge(**{FILE: None})
    code, out, _ = pair.open()
    assert code == ithildin.REFUSED
    (line,) = [one for one in refusals(out) if "holds no registration" in one]
    assert line.endswith(f"main holds no registration {NAME}. The owner's merge is the approval")


def test_a_registration_the_release_lacks_names_the_commit_to_run_from(pair: Pair) -> None:
    opened(pair)
    (pair.world.copy(RELEASE) / FILES / "chan-1.toml").unlink()
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and "chan-1.toml is not the release's" in err


def test_a_bundle_that_moves_the_path_is_caught_before_the_session(pair: Pair) -> None:
    opened(pair)
    model = "models/bollinger.py"
    pair.pin(pair.merge(**{model: pair.files[model] + "MORE = 1\n"}))
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and f"and the sample {NAME} opened on" in err


def test_a_choice_that_holds_no_registration_of_the_sample_is_caught(pair: Pair) -> None:
    opened(pair)
    put(pair.world.paper, bundle_pin_key(), choice(IMAGE_STRATEGIES))
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and "the pair paper's pins name cannot be judged" in err


def test_a_choice_that_holds_the_registration_and_not_the_strategy_is_caught(pair: Pair) -> None:
    data = toml(document("a" * 64, COMMENT))
    opened(pair, data=data)
    root = pair.world.copy(RELEASE)
    (root / FILES / f"{NAME}.toml").write_bytes(data)
    put(pair.world.paper, bundle_pin_key(), choice(IMAGE_STRATEGIES))
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and f"the pair paper's pins name does not run {BANDS}" in err


def test_a_registration_with_other_bytes_is_caught(pair: Pair) -> None:
    opened(pair)
    pair.pin(pair.merge(**{FILE: pair.files[FILE] + "# a word more\n"}))
    code, _, err = pair.verify()
    assert code == ithildin.REFUSED and f"holds other bytes for {NAME}" in err


def test_a_declared_end_is_said_and_asks_for_no_rollback(pair: Pair) -> None:
    opened(pair, path="b" * 64)
    end = {
        "format": 1, "registration": sha256_of(pair.files[FILE].encode()), "cause": "owner_ended",
        "reason": "its model changes", "declared_on": date(2026, 12, 28),
    }  # fmt: skip
    pair.pin(pair.merge(**{f"registrations/{NAME}.end.toml": toml(end).decode()}))
    code, out, err = pair.verify()
    assert (code, err) == (ithildin.DONE, "")
    assert f"declares the end of the sample {NAME}, as owner_ended" in out


def test_a_release_paper_can_no_longer_name_is_a_refusal(pair: Pair) -> None:
    opened(pair)
    put(pair.world.paper, release_pin_key(), json.dumps({"digest": SHOWN}).encode())
    assert SHOWN != PINNED and pair.verify()[0] == ithildin.REFUSED


# The setting.


@pytest.mark.parametrize(
    "text",
    [
        "", "repository = 'a/b'", "folder = 'x'", "repository = 'a'\nfolder = 'x'",
        "repository = 1\nfolder = 'x'", "repository = 'a/b'\nfolder = ''",
        "repository = 'a/b'\nfolder = '/x'", "repository = 'a/b'\nfolder = 'x/../..'",
        "repository = 'a/b'\nfolder = 'x'\nmore = 1", "repository =", "\xff",
    ],
)  # fmt: skip
def test_a_setting_out_of_its_form_is_refused_with_none_of_its_words(
    text: str, tmp_path: Path
) -> None:
    setting = tmp_path / "approving.toml"
    setting.write_bytes(text.encode("latin-1"))
    with pytest.raises(Refused) as refused:
        approving(setting)
    said = str(refused.value)
    assert said.startswith("~/.config/ithildin-runtime/approving.toml ")
    assert str(tmp_path) not in said and "a/b" not in said


def test_the_setting_names_the_repository_and_the_folder(tmp_path: Path) -> None:
    setting = tmp_path / "approving.toml"
    with pytest.raises(Refused, match=UNSET):
        approving(setting)
    setting.write_text(f'repository = "{KEPT}"\nfolder = "{FOLDER}"\n')
    found = approving(setting)
    assert (found.repository, found.folder) == (KEPT, FOLDER)
    assert isinstance(found.github, GhCli) and found.github._repository == KEPT
