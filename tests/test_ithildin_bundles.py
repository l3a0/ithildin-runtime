"""`ithildin bundle set`, for #954: which strategies shadow or paper runs next.

Each case runs the tool's `main` against a store in memory, a GitHub that hands out folders in
place of commits and a person whose typing is scripted. A refusal is judged by the store's
bytes, which it must leave as they were. No release reads the pin yet, so the cases that name a
bundle set `BUNDLE_READER` as #954's second pull request will.
"""

from __future__ import annotations

import io
import json
import re
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    ACCOUNTS,
    IMAGE_SCHEDULES,
    KeyExists,
    StoreUnavailable,
    bundle_key,
    bundle_pin_key,
    caps_key,
    check_cron,
    deploy_record_key,
    pin_change_key,
    plan_key,
    promotion_record_key,
    release_pin_key,
    sha256_of,
)
from ithildinruntime.journal import Journal, SampleOpenedEntry
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    SESSION_READY_MARGIN,
    SESSION_TIMER,
)
from ithildinruntime.runtime.ithildin import bundles
from ithildinruntime.runtime.ithildin.clears import Tools
from tests.support import gates, journals
from tests.support.bundles import files_of, made, record_of
from tests.support.journals import BY, GLD, USO, Memory, add, opening, planned
from tests.support.order_world import caps_blob

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = Path("src/ithildinruntime")
WRITER = "f" * 32
COMMIT, DIGEST, OTHER = "c" * 40, "sha256:" + "a" * 64, "sha256:" + "b" * 64
# Tuesday evening, after the close. The next session is Wednesday's.
NOW = datetime(2026, 12, 29, 22, 0, 0, 250_000, tzinfo=UTC)
NEXT = date(2026, 12, 30)
OPEN = datetime(2026, 12, 30, 16, 0, tzinfo=UTC)
CLOSE = datetime(2026, 12, 30, 21, 0, tzinfo=UTC)
PIN, CHANGE = bundle_pin_key(), pin_change_key(NOW)
DRILL = "drill_rest"
VINTAGE = "c6f37344aca5871ea96601e8cca20937df017a3a893d22fe251013a3796b2153"
CAPS = replace(
    gates.caps(),
    stress_vintage=VINTAGE,
    stress_through=date(2026, 9, 3),
    stress_move=Decimal("0.35"),
    stress_low=Decimal("0.01"),
    stress_high=Decimal("0.5"),
)


class Hub:
    """A GitHub whose one commit holds the files under `root`, this repository's by default."""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = root

    def tree(self, ref: str, into: Path) -> Path:
        assert ref == COMMIT and not any(into.iterdir())
        return self.root


def put(store: Memory, key: str, data: object) -> None:
    store.blobs[key] = data if isinstance(data, bytes) else (json.dumps(data) + "\n").encode()
    store._keys = sorted(store.blobs)


def stocked(store: Memory | None = None, environment: str = "shadow") -> Memory:
    """The environment's store, pinned to `DIGEST`, with caps, an opened journal and no choice."""
    store = Memory() if store is None else store
    account = f"{environment}1"
    put(store, release_pin_key(), {"digest": DIGEST})
    record = deploy_record_key if environment == "shadow" else promotion_record_key
    put(store, record(DIGEST), {"format": 1, "digest": DIGEST, "commit": COMMIT})
    put(store, caps_key(account), caps_blob(CAPS, account))
    add(journal(store, account), opening(account=account), NOW - timedelta(days=9))
    return store


def journal(store: Memory, account: str = "shadow1") -> Journal:
    return Journal(store, account, WRITER)


def never(prompt: str) -> str:
    raise AssertionError(f"it asked {prompt!r} before it had checked")


def willing(environment: str = "shadow") -> Callable[[str], str]:
    """A person who has moved the dead-man check and means the environment."""
    return lambda prompt: "moved" if "moved" in prompt else environment


def run(
    store: Memory,
    *choice: str,
    environment: str = "shadow",
    typed: Callable[[str], str] | None = None,
    now: datetime | Callable[[], datetime] = NOW,
    hub: Hub | None = None,
    why: str = "the drill",
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    clock = now if callable(now) else lambda: now
    tools = Tools(store, lambda: BY, hub or Hub(), clock, writer=WRITER)
    code = ithildin.main(
        ["bundle", "set", "--environment", environment, *choice, "--reason", why],
        tools=lambda place: tools,
        ask=typed or willing(environment),
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def names(store: Memory) -> str:
    return json.loads(store.blobs[PIN])["strategies"]


def refused(store: Memory, said: str, *choice: str, **how) -> None:
    """The move is refused for `said` in one line, and the store holds what it held."""
    before = dict(store.blobs)
    code, _, err = run(store, *choice, **how)
    assert (code, err.count("\n")) == (ithildin.REFUSED, 1), err
    assert re.search(said, err), err
    assert store.blobs == before


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A release that reads the pin, as #954's second pull request makes it."""
    monkeypatch.setattr(bundles, "BUNDLE_READER", 1)


def drilled(root: Path, **files: str) -> bytes:
    """The drill's example at two times one cron expression fires at, built in `root`."""
    table = files_of(DRILL)["table.toml"]
    fits = table.replace(", 'close-20'", "")
    assert fits != table
    return made(root, **{"table.toml": fits, **files})


@pytest.fixture(scope="module")
def drill(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """The bundle of the public drill strategy, under `s00`."""
    return drilled(tmp_path_factory.mktemp("drill"))


@pytest.fixture(scope="module")
def bands(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """The bundle of the public band strategy, under `s01`."""
    return made(tmp_path_factory.mktemp("bands"), "chan_bollinger")


def running(data: bytes, store: Memory | None = None) -> Memory:
    """Shadow's store, whose pin names the bundle in `data`."""
    store = stocked(store)
    put(store, bundle_key(sha256_of(data)), data)
    put(store, PIN, {"strategies": sha256_of(data)})
    return store


def holding(store: Memory, strategy: str, instrument=GLD, state: str = "Filled") -> Memory:
    book, order = journal(store), planned(1, 3, instrument, strategy)
    add(book, journals.read(), NOW)
    add(book, journals.decision(order), NOW)
    for record in journals.route(state, order):
        add(book, record, NOW)
    return store


# The image's strategies, which is all the command takes until a release reads the pin


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_an_environment_with_no_pin_is_given_the_images_strategies(environment: str) -> None:
    store = stocked(environment=environment)
    before = set(store.blobs)
    code, out, err = run(store, "--image", environment=environment)
    assert (code, err) == (ithildin.DONE, "")
    assert store.blobs[PIN] == b'{"strategies": "image"}\n'
    assert set(store.blobs) - before == {PIN, CHANGE}
    assert json.loads(store.blobs[CHANGE]) == {
        "format": 1, "digest": DIGEST, "strategies": "image", "replaced_strategies": "image",
        "at": "2026-12-29T22:00:00.250000Z", "by": BY, "why": "the drill",
    }  # fmt: skip
    # Nothing it runs changes, so nobody is asked to move the dead-man check.
    assert "dead-man" not in out and BY not in out
    assert f"{environment}'s pin names the image's strategies. The session of {NEXT}" in out


def test_a_second_run_finds_nothing_to_do() -> None:
    store = stocked()
    assert run(store, "--image")[0] == ithildin.DONE
    before = dict(store.blobs)
    code, out, err = run(store, "--image", typed=never)
    assert (code, err, store.blobs) == (ithildin.DONE, "", before)
    assert out == "nothing to do: shadow's pin names the image's strategies already\n"


def test_no_bundle_is_taken_while_no_release_reads_the_pin(drill: bytes, tmp_path: Path) -> None:
    assert bundles.BUNDLE_READER is None
    store = stocked()
    put(store, bundle_key(sha256_of(drill)), drill)
    drilled(tmp_path)
    for choice in (("--bundle", sha256_of(drill)), ("--folder", str(tmp_path))):
        refused(store, "no release reads the pin yet", *choice, typed=never)


@pytest.mark.parametrize(
    "argv",
    [
        ["--environment", "shadow", "--reason", "x"],
        ["--environment", "shadow", "--image"],
        ["--environment", "shadow", "--image", "--reason", "  "],
        ["--environment", "shadow", "--image", "--bundle", "a" * 64, "--reason", "x"],
        ["--environment", "live", "--image", "--reason", "x"],
    ],
)
def test_a_command_that_names_no_one_choice_is_a_usage_error(argv: list[str]) -> None:
    def tools(place: object) -> Tools:
        raise AssertionError("it opened a session")

    code = ithildin.main(["bundle", "set", *argv], tools=tools, err=io.StringIO())
    assert code == ithildin.USAGE


def test_nothing_is_written_until_the_environment_is_typed() -> None:
    refused(stocked(), "shadow was not typed", "--image", typed=lambda _: "paper")


# A bundle


def test_a_folder_is_built_published_and_pinned_in_that_order(
    reads: None, drill: bytes, tmp_path: Path
) -> None:
    drilled(tmp_path)
    store, written = stocked(), []
    create, replaces = store.create, store.replace_if_match
    store.create = lambda key, *a: (written.append(key), create(key, *a))[1]
    store.replace_if_match = lambda key, *a: (written.append(key), replaces(key, *a))[1]
    code, out, err = run(store, "--folder", str(tmp_path))
    assert (code, err) == (ithildin.DONE, "")
    sha = sha256_of(drill)
    assert written == [CHANGE, bundle_key(sha), PIN]
    assert (names(store), store.blobs[bundle_key(sha)]) == (sha, drill)
    record = json.loads(store.blobs[CHANGE])
    assert (record["strategies"], record["replaced_strategies"]) == (sha, "image")
    assert f"shadow's pin names the bundle {sha}. The session of {NEXT} takes it" in out


def test_a_stored_bundle_is_pinned_by_its_hash_and_left_again(reads: None, drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    assert run(store, "--bundle", sha)[0] == ithildin.DONE
    assert names(store) == sha
    later = NOW + timedelta(minutes=1)
    assert run(store, "--image", now=later)[0] == ithildin.DONE
    assert names(store) == "image" and store.blobs[bundle_key(sha)] == drill
    assert json.loads(store.blobs[pin_change_key(later)])["replaced_strategies"] == sha


@pytest.mark.parametrize("sha256", ["B" * 64, "a" * 63, "../pin", "image"])
def test_a_name_that_is_no_hash_is_refused(reads: None, sha256: str) -> None:
    refused(stocked(), "is no bundle's name", "--bundle", sha256, typed=never)


def test_a_bundle_that_is_not_stored_is_refused(reads: None) -> None:
    refused(stocked(), "no bundle is stored at", "--bundle", "a" * 64, typed=never)


def test_a_stored_bundle_whose_bytes_are_not_its_names_is_refused(
    reads: None, drill: bytes, bands: bytes
) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), bands)
    refused(store, "this checkout refuses the bundle", "--bundle", sha, typed=never)


def test_a_folder_that_makes_no_bundle_is_refused_and_its_text_is_not_quoted(
    reads: None, tmp_path: Path
) -> None:
    drilled(tmp_path)
    settings = tmp_path / "strategies/s00.toml"
    settings.write_text(settings.read_text() + '\n[planted]\nsecret = "zebra"\nsecret = 1\n')
    before = stocked()
    code, out, err = run(before, "--folder", str(tmp_path), typed=never)
    assert code == ithildin.REFUSED and "this checkout refuses the bundle" in err
    assert "zebra" not in out + err and "planted" not in out + err
    refused(before, "no bundle could be built", "--folder", str(tmp_path / "none"), typed=never)


def test_a_bundle_that_adds_rows_for_data_says_they_are_not_judged(
    reads: None, tmp_path: Path
) -> None:
    text = (ROOT / PACKAGE / "data/price_kinds.csv").read_text().splitlines()[0]
    drilled(tmp_path, **{"reference/price_kinds.csv": text + "\n"})
    code, out, err = run(stocked(), "--folder", str(tmp_path))
    assert (code, err) == (ithildin.DONE, "")
    assert "which this command cannot judge" in out


# The release's own rules


def release(tmp_path: Path) -> Path:
    """A copy of this checkout's package for a test to edit."""
    skipped = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / PACKAGE, tmp_path / PACKAGE, ignore=skipped)
    return tmp_path


def test_a_copy_of_the_same_files_is_the_release(tmp_path: Path) -> None:
    assert run(stocked(), "--image", hub=Hub(release(tmp_path)))[0] == ithildin.DONE


@pytest.mark.parametrize(
    "path",
    [
        "core/bundle.py", "core/sessions-xnys.csv", "core/stress_moves.toml",
        "strategies/drill_rest.toml", "data/splits.csv", "alpha/models.py",
        "runtime/ithildin/bundles.py",
    ],
)  # fmt: skip
def test_a_checkout_that_is_not_the_release_names_the_commit_to_run_from(
    path: str, tmp_path: Path
) -> None:
    root = release(tmp_path)
    file = root / PACKAGE / path
    file.write_bytes(file.read_bytes() + b"\n")
    said = f"this checkout's {re.escape(path)} is not .* checkout of commit {COMMIT}"
    refused(stocked(), said, "--image", hub=Hub(root), typed=never)


def test_a_file_the_release_has_and_this_checkout_lacks_is_a_difference(tmp_path: Path) -> None:
    root = release(tmp_path)
    file = root / PACKAGE / "registrations/chan-9.toml"
    file.parent.mkdir(exist_ok=True)
    file.write_text("")
    refused(stocked(), "registrations/chan-9.toml", "--image", hub=Hub(root), typed=never)


def test_a_release_from_before_the_command_says_to_wait(tmp_path: Path) -> None:
    root = release(tmp_path)
    (root / PACKAGE / "runtime/ithildin/bundles.py").unlink()
    refused(stocked(), "is from before this command. Wait", "--image", hub=Hub(root), typed=never)


def test_a_release_that_moves_while_the_person_types_is_refused() -> None:
    store = stocked()

    def typed(_: str) -> str:
        put(store, release_pin_key(), {"digest": OTHER})
        return "shadow"

    code, _, err = run(store, "--image", typed=typed)
    assert code == ithildin.REFUSED and "release moved while this command waited" in err
    assert PIN not in store.blobs and CHANGE not in store.blobs


# What it would strand


@pytest.mark.parametrize("state", ["Filled", "Acknowledged"])
def test_a_position_or_a_live_order_of_a_strategy_left_out_is_refused(
    reads: None, drill: bytes, state: str
) -> None:
    store, sha = holding(stocked(), DRILL, state=state), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    said = f"holds a position or a live order of {DRILL}, and the choice does not run {DRILL}"
    refused(store, said, "--bundle", sha, typed=never)
    # A choice that still runs it is the way out.
    assert run(store, "--image")[0] == ithildin.DONE


def test_a_move_back_across_two_strategies_is_refused_by_the_one_that_holds(
    reads: None, drill: bytes, bands: bytes
) -> None:
    store = holding(running(bands), "s01")
    put(store, bundle_key(sha256_of(drill)), drill)
    refused(store, "does not run s01", "--bundle", sha256_of(drill), typed=never)
    refused(store, "does not run s01", "--image", typed=never)


def test_an_instrument_the_choice_drops_is_refused_and_a_new_model_is_not(
    reads: None, drill: bytes, tmp_path: Path
) -> None:
    changed = drilled(
        tmp_path / "model",
        **{"models/alternate.py": (ROOT / PACKAGE / "alpha/alternate.py").read_text() + "\n# 2\n"},
    )
    assert changed != drill
    store = holding(running(drill), "s00", USO)
    assert run(store, "--folder", str(tmp_path / "model"))[0] == ithildin.DONE
    assert names(store) == sha256_of(changed)

    choice = bundles._judged(drill, sha256_of(drill))
    fewer = replace(choice.bundle.strategies[0], instruments=(GLD,))
    less = replace(choice, bundle=replace(choice.bundle, strategies=(fewer,)))
    tools = Tools(store, lambda: BY, Hub(), lambda: NOW, writer=WRITER)
    with pytest.raises(bundles.Refused, match="drops an instrument of s00"):
        bundles._journal(tools, ACCOUNTS["shadow1"], less)


def test_a_position_opened_while_the_person_types_is_seen(reads: None, drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)

    def typed(prompt: str) -> str:
        if "moved" in prompt:
            return "moved"
        holding(store, DRILL)
        return "shadow"

    code, _, err = run(store, "--bundle", sha, typed=typed)
    assert code == ithildin.REFUSED and f"does not run {DRILL}" in err
    assert PIN not in store.blobs and CHANGE not in store.blobs


@pytest.mark.parametrize("holds", ["nothing", "other bytes"])
def test_a_sample_whose_registration_the_choice_lacks_is_refused(
    holds: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sha = stocked(), "a" * 64
    entry = SampleOpenedEntry("chan-1", sha, DRILL, sha, date(2026, 12, 7), b"{}", sha, BY)
    add(journal(store), entry, NOW)
    if holds == "other bytes":
        reader = "ithildinruntime.core.registration.RegistrationFiles"
        monkeypatch.setattr(f"{reader}.holds", lambda self, name: name == "chan-1.toml")
        monkeypatch.setattr(f"{reader}.read", lambda self, name, where: b"other")
    refused(store, "opened the sample chan-1, and the choice holds no", "--image", typed=never)


# The hard caps


def test_caps_that_name_another_strategys_stress_record_are_refused(
    reads: None, drill: bytes, tmp_path: Path
) -> None:
    other = "d" * 64
    text = made_record(tmp_path, other)
    store = stocked()
    put(store, bundle_key(sha256_of(text)), text)
    said = "hard caps do not fit s00, .*stress_vintage, stress_through and stress_move"
    refused(store, said, "--bundle", sha256_of(text), typed=never)
    # And the other way, once the caps name the bundle's record.
    put(store, caps_key("shadow1"), caps_blob(replace(CAPS, stress_vintage=other), "shadow1"))
    refused(store, "hard caps do not fit drill_rest", "--image", typed=never)
    assert run(store, "--bundle", sha256_of(text))[0] == ithildin.DONE


def made_record(root: Path, vintage: str) -> bytes:
    record = record_of(DRILL, "s00").replace(VINTAGE, vintage)
    return drilled(root, **{"reference/stress_moves.toml": record})


def test_an_account_with_no_caps_or_unreadable_caps_is_refused() -> None:
    store = stocked()
    put(store, caps_key("shadow1"), b"{")
    refused(store, "shadow1's hard caps cannot be used", "--image", typed=never)
    del store.blobs[caps_key("shadow1")]
    refused(store, "caps.json is not stored", "--image", typed=never)


# The dead-man check


def test_a_change_of_the_dead_man_cron_prints_both_and_waits_for_the_word(
    reads: None, bands: bytes
) -> None:
    store, sha = stocked(), sha256_of(bands)
    put(store, bundle_key(sha), bands)
    asked: list[str] = []

    def typed(prompt: str) -> str:
        asked.append(prompt)
        return willing()(prompt)

    code, out, err = run(store, "--bundle", sha, typed=typed)
    assert (code, err) == (ithildin.DONE, "")
    old = ENVIRONMENTS["shadow"].deployment.check_cron
    assert f"dead-man check runs at `{old}` now, and the choice needs `40 15 * * 1-5`" in out
    assert asked == ["Type moved once it is set: ", "Type shadow to go on: "]
    before = dict(store.blobs)
    code, _, err = run(store, "--image", typed=lambda _: "shadow")
    assert code == ithildin.REFUSED and "moved was not typed" in err
    assert store.blobs == before


def test_a_bundle_no_one_cron_fits_is_refused(reads: None, tmp_path: Path) -> None:
    made(tmp_path)
    said = "dead-man check cannot follow the choice: no one cron expression"
    refused(stocked(), said, "--folder", str(tmp_path), typed=never)


# The hours


def test_a_change_waits_for_the_close_once_the_days_plan_is_stored(
    reads: None, drill: bytes
) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    said = "the plan of 2026-12-30 is stored.* until the close at 21:00 UTC"
    refused(store, said, "--bundle", sha, now=OPEN, typed=never)
    last = CLOSE - timedelta(seconds=1)
    refused(store, said, "--bundle", sha, now=last, typed=never)
    code, out, _ = run(store, "--bundle", sha, now=CLOSE)
    assert code == ithildin.DONE and "The session of 2026-12-31 takes it" in out


def test_a_corrected_choice_of_the_same_strategies_goes_through_during_a_session(
    reads: None, drill: bytes, tmp_path: Path
) -> None:
    store = running(drill)
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    model = (ROOT / PACKAGE / "alpha/alternate.py").read_text() + "\n# corrected\n"
    drilled(tmp_path, **{"models/alternate.py": model})
    code, out, err = run(store, "--folder", str(tmp_path), now=OPEN)
    assert (code, err) == (ithildin.DONE, "")
    assert "The session of 2026-12-31 takes it" in out


def test_with_no_plan_stored_a_corrected_choice_can_still_save_the_day(
    reads: None, drill: bytes
) -> None:
    starts = datetime(2026, 12, 30, 14, 0, tzinfo=UTC)
    due = starts + timedelta(minutes=30)
    # The pin names a bundle this release refuses, so what the run read is not known.
    store = running(drill)
    put(store, bundle_key(sha256_of(drill)), b"{}")
    for at in (starts, due - timedelta(seconds=1)):
        refused(store, "is starting and has stored no plan", "--image", now=at, typed=never)
    for at in (starts - timedelta(seconds=1), due):
        before = dict(store.blobs)
        code, out, err = run(store, "--image", now=at)
        assert (code, err) == (ithildin.DONE, "")
        assert "The session of 2026-12-30 takes it" in out
        store = Memory(before)


def test_the_window_a_run_starts_in_is_the_hosts_own() -> None:
    timer = datetime.combine(NEXT, SESSION_TIMER.local)
    assert SESSION_TIMER == bundles._RUN_STARTS
    assert (timer + SESSION_READY_MARGIN).time() == bundles._PLAN_DUE.local


def test_a_plan_stored_while_the_command_ran_is_said_loudly(reads: None, drill: bytes) -> None:
    early = datetime(2026, 12, 30, 13, 59, tzinfo=UTC)
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    create = store.create

    def creates(key: str, data: bytes, sha256: str) -> str:
        tag = create(key, data, sha256)
        if key == PIN:
            put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
        return tag

    store.create = creates
    code, _, err = run(store, "--bundle", sha, now=early)
    assert code == ithildin.REFUSED and names(store) == sha
    assert "the pin moved, and the plan of 2026-12-30 was stored while this command ran" in err


def test_the_session_that_takes_the_pin_skips_a_holiday() -> None:
    friday = datetime(2027, 1, 1, 15, 0, tzinfo=UTC)
    code, out, _ = run(stocked(), "--image", now=friday)
    assert code == ithildin.DONE and "The session of 2027-01-04 takes it" in out


# A pin that names nothing, and a run stopped part way


@pytest.mark.parametrize("held", [b"{", b"[]", {"strategies": "none"}, {"strategies": None}])
def test_a_pin_that_names_nothing_is_replaced_and_never_reads_as_the_image(held: object) -> None:
    store = stocked()
    put(store, PIN, held)
    asked: list[str] = []

    def typed(prompt: str) -> str:
        asked.append(prompt)
        return willing()(prompt)

    code, out, err = run(store, "--image", typed=typed)
    assert (code, err, names(store)) == (ithildin.DONE, "", "image")
    assert len(asked) == 2 and "a time that could not be read" in out
    assert json.loads(store.blobs[CHANGE])["replaced_strategies"] is None


class Faulty(Memory):
    """A store whose one write fails as told, before or after it lands."""

    key, error, lands = "", None, False

    def _fail(self, key: str, write: Callable[[], str]) -> str:
        if self.error is None or key != self.key:
            return write()
        error, self.error = self.error, None
        if self.lands:
            write()
        raise error

    def create(self, key: str, data: bytes, sha256: str) -> str:
        return self._fail(key, lambda: super(Faulty, self).create(key, data, sha256))

    def replace_if_match(self, key: str, data: bytes, sha256: str, etag: str) -> str:
        return self._fail(
            key, lambda: super(Faulty, self).replace_if_match(key, data, sha256, etag)
        )


@pytest.mark.parametrize("held", ["no pin", "a pin"])
@pytest.mark.parametrize("lands", [True, False])
@pytest.mark.parametrize("stop", [KeyboardInterrupt(), StoreUnavailable("k", "no answer")])
@pytest.mark.parametrize("at", ["record", "bundle", "pin"])
def test_a_run_stopped_at_any_write_is_finished_by_the_same_command(
    reads: None, drill: bytes, tmp_path: Path, at: str, stop: BaseException, lands: bool, held: str
) -> None:
    drilled(tmp_path)
    sha = sha256_of(drill)
    store = stocked(Faulty())
    if held == "a pin":
        put(store, PIN, {"strategies": "image"})
    store.key = {"record": CHANGE, "bundle": bundle_key(sha), "pin": PIN}[at]
    store.error, store.lands = stop, lands
    code, _, err = run(store, "--folder", str(tmp_path))
    # Only a pin write whose lost answer the read back settles ends the first run well.
    settled = at == "pin" and lands and isinstance(stop, StoreUnavailable)
    assert code == (ithildin.DONE if settled else ithildin.UNREACHABLE), err
    if at != "pin":
        assert (names(store) if PIN in store.blobs else "image") == "image"
    later = NOW + timedelta(minutes=1)
    code, out, err = run(store, "--folder", str(tmp_path), now=later)
    assert (code, err) == (ithildin.DONE, "")
    assert (names(store), store.blobs[bundle_key(sha)]) == (sha, drill)
    assert out.startswith("nothing to do") is (at == "pin" and lands)


def test_a_pin_another_writer_moved_is_never_written_over(reads: None, drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, PIN, {"strategies": "image"})
    put(store, bundle_key(sha), drill)
    theirs = {"strategies": "e" * 64}
    replaces = store.replace_if_match

    def raced(key: str, data: bytes, sha256: str, etag: str) -> str:
        put(store, PIN, theirs)
        return replaces(key, data, sha256, etag)

    store.replace_if_match = raced
    code, _, err = run(store, "--bundle", sha)
    assert (
        code == ithildin.REFUSED and f"another writer moved the pin to the bundle {'e' * 64}" in err
    )
    assert names(store) == "e" * 64


def test_a_first_pin_another_writer_stored_is_never_written_over(reads: None, drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    create = store.create

    def raced(key: str, data: bytes, sha256: str) -> str:
        if key == PIN:
            put(store, PIN, {"strategies": sha})
            raise KeyExists(key, "the key already holds a blob")
        return create(key, data, sha256)

    store.create = raced
    code, _, err = run(store, "--image")
    assert code == ithildin.REFUSED and "another writer moved the pin" in err
    assert names(store) == sha


def test_a_store_that_refuses_the_login_says_who_may_write() -> None:
    store = stocked(Faulty())
    store.key, store.error = PIN, StoreUnavailable(PIN, "403 AccessDenied")
    code, _, err = run(store, "--image")
    assert code == ithildin.REFUSED
    assert "the store refused this login" in err and "the owner's alone" in err


@pytest.mark.parametrize("key", [PIN, caps_key("shadow1"), plan_key("shadow", "2026-12-30")])
def test_a_read_nothing_answered_ends_unreached_and_writes_nothing(key: str) -> None:
    store = stocked()
    before = dict(store.blobs)
    for name in ("get", "head"):
        real = getattr(store, name)

        def fails(asked: str, real=real):
            if asked == key:
                raise StoreUnavailable(asked, "503 SlowDown")
            return real(asked)

        setattr(store, name, fails)
    code, _, err = run(store, "--image", now=OPEN, typed=never)
    assert code == ithildin.UNREACHABLE and "503 SlowDown" in err
    assert store.blobs == before


# The schedules the tool compares


def test_the_images_schedules_are_the_ones_each_environment_runs() -> None:
    for place in ACCOUNTS.values():
        deployment = ENVIRONMENTS[place.environment].deployment
        times = {name: IMAGE_SCHEDULES[name] for name in place.strategies}
        assert deployment.schedules == times
        assert deployment.check_cron == check_cron(times)
