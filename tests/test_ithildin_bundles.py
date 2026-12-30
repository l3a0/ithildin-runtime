"""`ithildin bundle set`, for #954: which strategies shadow or paper runs next.

Each case runs the tool's `main` against a store in memory, a GitHub that hands out folders in
place of commits and a person whose typing is scripted. A refusal is judged by the store's
bytes, which it must leave as they were.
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
from types import SimpleNamespace

import pytest

from ithildinruntime.core import (
    ACCOUNTS,
    IMAGE_SCHEDULES,
    SUITE,
    Account,
    Halt,
    KeyExists,
    RegistrationFiles,
    StoreUnavailable,
    StrategySource,
    bundle_key,
    bundle_pin_key,
    caps_key,
    check_cron,
    decision_path_version,
    deploy_record_key,
    load_sessions,
    pin_change_key,
    plan_key,
    promotion_record_key,
    read_bundle,
    release_pin_key,
    sha256_of,
)
from ithildinruntime.core.comparison import Compared
from ithildinruntime.journal import Journal, SampleEndedEntry, SampleOpenedEntry, SuiteEntry
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    SESSION_TIMER,
    what_runs,
)
from ithildinruntime.runtime.ithildin import bundles
from ithildinruntime.runtime.ithildin.clears import Tools
from tests.support import gates, journals
from tests.support.bundles import answer, files_of, made, record_of
from tests.support.journals import BY, GLD, USO, Memory, add, opening, planned
from tests.support.order_world import caps_blob
from tests.test_ithildin_reads import ReadOnly
from tests.test_promote_paper import write_session
from tests.test_registration import COMPLETE, toml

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
    """The environment's store, pinned to `DIGEST` and the image's strategies, with caps and an
    opened journal."""
    store = Memory() if store is None else store
    account = f"{environment}1"
    put(store, release_pin_key(), {"digest": DIGEST})
    record = deploy_record_key if environment == "shadow" else promotion_record_key
    put(store, record(DIGEST), {"format": 1, "digest": DIGEST, "commit": COMMIT})
    put(store, caps_key(account), caps_blob(CAPS, account))
    add(journal(store, account), opening(account=account), NOW - timedelta(days=9))
    put(store, PIN, {"strategies": "image"})
    return store


def bare(store: Memory | None = None, environment: str = "shadow") -> Memory:
    """The same store before the owner has stored the strategies' pin."""
    store = stocked(store, environment)
    del store.blobs[PIN]
    store._keys = sorted(store.blobs)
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
    out: io.StringIO | None = None,
    shadow: Memory | None = None,
) -> tuple[int, str, str]:
    out, err = out or io.StringIO(), io.StringIO()
    clock = now if callable(now) else lambda: now
    tools = Tools(store, lambda: BY, hub or Hub(), clock, writer=WRITER)
    code = ithildin.main(
        ["bundle", "set", "--environment", environment, *choice, "--reason", why],
        tools=lambda place: tools,
        readers=lambda place: replace(tools, store=_only(shadow, place)),
        ask=typed or willing(environment),
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def _only(shadow: Memory | None, place: Account) -> Memory:
    assert shadow is not None and place.environment == "shadow", "it read shadow's store"
    return ReadOnly(shadow.blobs)


def names(store: Memory) -> str:
    return json.loads(store.blobs[PIN])["strategies"]


def refused(store: Memory, said: str, *choice: str, **how) -> None:
    """The move is refused for `said` in one line, and the store holds what it held."""
    before = dict(store.blobs)
    code, _, err = run(store, *choice, **how)
    assert (code, err.count("\n")) == (ithildin.REFUSED, 1), err
    assert re.search(said, err), err
    assert store.blobs == before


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


def settings(old: str, new: str) -> dict[str, str]:
    """The drill's own settings with one line changed, by the path a bundle holds them at."""
    path = "strategies/s00.toml"
    text = files_of(DRILL)[path]
    assert old in text
    return {path: text.replace(old, new)}


def running(data: bytes, store: Memory | None = None) -> Memory:
    """Shadow's store, whose pin names the bundle in `data`."""
    store = stocked(store)
    put(store, bundle_key(sha256_of(data)), data)
    put(store, PIN, {"strategies": sha256_of(data)})
    return store


def holding(
    store: Memory, strategy: str, qty: object = 1, instrument=GLD, state: str = "Filled"
) -> Memory:
    book, order = journal(store), planned(1, qty, instrument, strategy)
    add(book, journals.read(), NOW)
    add(book, journals.decision(order), NOW)
    for record in journals.route(state, order):
        add(book, record, NOW)
    return store


# The image's strategies


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_an_environment_with_no_pin_is_given_the_images_strategies(environment: str) -> None:
    store = bare(environment=environment)
    before = set(store.blobs)
    code, out, err = run(store, "--image", environment=environment)
    assert (code, err) == (ithildin.DONE, "")
    assert store.blobs[PIN] == b'{"strategies": "image"}\n'
    assert set(store.blobs) - before == {PIN, CHANGE}
    assert json.loads(store.blobs[CHANGE]) == {
        "format": 1, "digest": DIGEST, "strategies": "image", "replaced_strategies": None,
        "at": "2026-12-29T22:00:00.250000Z", "by": BY, "why": "the drill",
    }  # fmt: skip
    # Its last session halted on the missing pin, so nothing says what the dead-man check watches.
    assert f"{environment} runs nothing, since no pin says which strategies are its own, now" in out
    assert "dead-man check runs at `a time that could not be read` now" in out and BY not in out
    assert f"{environment}'s pin names the image's strategies. The session of {NEXT}" in out


def test_a_second_run_finds_nothing_to_do() -> None:
    store = bare()
    assert run(store, "--image")[0] == ithildin.DONE
    before = dict(store.blobs)
    code, out, err = run(store, "--image", typed=never)
    assert (code, err, store.blobs) == (ithildin.DONE, "", before)
    old = ENVIRONMENTS["shadow"].deployment.check_cron
    assert out == (
        "nothing to do: shadow's pin names the image's strategies already\n"
        f"shadow1's dead-man check has to be set to `{old}`, in New York time\n"
    )


def test_a_first_pin_stored_once_the_run_started_needs_its_start_again() -> None:
    code, out, _ = run(bare(), "--image", now=STARTS + timedelta(minutes=1))
    assert code == ithildin.DONE and "takes this choice only if its start runs again" in out
    # Before it, the run about to start reads the pin.
    code, out, _ = run(bare(), "--image", now=STARTS - timedelta(minutes=1))
    assert code == ithildin.DONE and "The session of 2026-12-30 takes it" in out


def test_a_first_pin_that_landed_unanswered_is_the_move(drill: bytes) -> None:
    store = bare(Faulty())
    store.key, store.error, store.lands = PIN, StoreUnavailable(PIN, "no answer"), True
    code, out, err = run(store, "--image")
    assert (code, err, names(store)) == (ithildin.DONE, "", "image")
    assert "shadow's pin names the image's strategies. The session of 2026-12-30 takes it" in out


def test_a_rerun_says_the_times_the_bundle_the_pin_names_needs(bands: bytes) -> None:
    out = run(running(bands), "--bundle", sha256_of(bands), typed=never)[1]
    assert "shadow1's dead-man check has to be set to `40 15 * * 1-5`, in New York time" in out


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
    refused(bare(), "shadow was not typed", "--image", typed=lambda _: "paper")


# A bundle


def test_a_folder_is_built_published_and_pinned_in_that_order(drill: bytes, tmp_path: Path) -> None:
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


def test_a_stored_bundle_is_pinned_by_its_hash_and_left_again(drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    assert run(store, "--bundle", sha)[0] == ithildin.DONE
    assert names(store) == sha
    later = NOW + timedelta(minutes=1)
    assert run(store, "--image", now=later)[0] == ithildin.DONE
    assert names(store) == "image" and store.blobs[bundle_key(sha)] == drill
    assert json.loads(store.blobs[pin_change_key(later)])["replaced_strategies"] == sha


@pytest.mark.parametrize("sha256", ["B" * 64, "a" * 63, "../pin", "image"])
def test_a_name_that_is_no_hash_is_refused(sha256: str) -> None:
    refused(stocked(), "is no bundle's name", "--bundle", sha256, typed=never)


def test_a_bundle_that_is_not_stored_is_refused() -> None:
    refused(stocked(), "no bundle is stored at", "--bundle", "a" * 64, typed=never)


def test_a_stored_bundle_whose_bytes_are_not_its_names_is_refused(
    drill: bytes, bands: bytes
) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), bands)
    refused(store, "this checkout refuses the bundle", "--bundle", sha, typed=never)


def test_a_folder_that_makes_no_bundle_is_refused_and_its_text_is_not_quoted(
    tmp_path: Path,
) -> None:
    drilled(tmp_path)
    settings = tmp_path / "strategies/s00.toml"
    settings.write_text(settings.read_text() + '\n[planted]\nsecret = "zebra"\nsecret = 1\n')
    before = stocked()
    code, out, err = run(before, "--folder", str(tmp_path), typed=never)
    assert code == ithildin.REFUSED and "this checkout refuses the bundle" in err
    assert "zebra" not in out + err and "planted" not in out + err
    refused(before, "no bundle could be built", "--folder", str(tmp_path / "none"), typed=never)


def test_a_bundle_says_what_only_a_worker_judges(drill: bytes) -> None:
    store = running(drill)
    assert "cannot judge what a worker reads" not in run(store, "--image")[1]
    _, out, _ = run(store, "--bundle", sha256_of(drill), now=NOW + timedelta(minutes=1))
    assert "cannot judge what a worker reads" in out and "A worker halts the session" in out


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        ("[risk.max_order_qty]\n", "[risk.max_order_qty]\nZEBRA = 7\n", "core.written_limits"),
        ("loss_stop = 200", "loss_stop = -73519.25", "core.written_limits"),
    ],
)
def test_a_refusal_of_a_bundles_limits_quotes_none_of_it(
    tmp_path: Path, old: str, new: str, said: str
) -> None:
    drilled(tmp_path, **settings(old, new))
    code, out, err = run(stocked(), "--folder", str(tmp_path), typed=never)
    assert code == ithildin.REFUSED and said in err and "strategies/s00.toml" in err
    assert not re.search("ZEBRA|73519", out + err)


def test_a_refusal_of_caps_below_a_bundles_record_quotes_no_figure(tmp_path: Path) -> None:
    drilled(tmp_path)
    figure = re.search(r'(?m)^stress_move = "?([\d.]+)', record_of(DRILL, "s00")).group(1)
    store = stocked()
    low = replace(CAPS, stress_move=Decimal("0.02"))
    put(store, caps_key("shadow1"), caps_blob(low, "shadow1"))
    code, out, err = run(store, "--folder", str(tmp_path), typed=never)
    assert code == ithildin.REFUSED and "hard caps do not fit s00, so every decision" in err
    assert figure not in out + err


def test_a_bundle_stored_with_other_bytes_moves_nothing(drill: bytes, tmp_path: Path) -> None:
    drilled(tmp_path)
    store = stocked()
    put(store, bundle_key(sha256_of(drill)), b"other")
    code, _, err = run(store, "--folder", str(tmp_path))
    assert code == ithildin.REFUSED and "holds other bytes, and the pin did not move" in err
    assert names(store) == "image" and store.blobs[bundle_key(sha256_of(drill))] == b"other"


def test_the_person_reads_what_runs_now_and_what_will(drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    _, out, _ = run(store, "--bundle", sha)
    assert (
        f"shadow runs the image's strategies now, and will run the bundle {sha} from the session "
        f"of {NEXT}, because the drill\n"
    ) in out


@pytest.mark.parametrize("account", ["shadow1", "paper1"])
def test_a_choice_is_what_the_release_works_out_for_each_account(
    account: str, tmp_path: Path
) -> None:
    table = files_of(DRILL)["table.toml"].replace(
        "[accounts.paper1]\ns00 = ['10:00', '10:20', 'close-20']",
        "[accounts.paper1]\ns00 = ['11:00']",
    )
    assert "11:00" in table
    data = made(tmp_path, **{"table.toml": table})
    place = ACCOUNTS[account]
    choice = bundles._judged(data, sha256_of(data))
    runs = what_runs(replace(ENVIRONMENTS[place.environment], strategies_from=answer(data)))
    assert choice.schedules(place) == runs.schedules
    assert choice.strategies(place) == runs.source.strategies(runs.schedules)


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
        "alpha/bollinger.py", "cost/model.py", "runtime/ithildin/bundles.py", "journal/book.py",
    ],
)  # fmt: skip
def test_a_checkout_that_is_not_the_release_names_the_commit_to_run_from(
    path: str, tmp_path: Path
) -> None:
    root = release(tmp_path)
    file = root / PACKAGE / path
    file.write_bytes(file.read_bytes() + b"\n")
    said = f"this checkout's {re.escape(path)} is not .* checkout of commit {COMMIT}"
    refused(bare(), said, "--image", hub=Hub(root), typed=never)


def test_a_file_the_release_has_and_this_checkout_lacks_is_a_difference(tmp_path: Path) -> None:
    root = release(tmp_path)
    file = root / PACKAGE / "registrations/chan-9.toml"
    file.parent.mkdir(exist_ok=True)
    file.write_text("")
    refused(bare(), "registrations/chan-9.toml", "--image", hub=Hub(root), typed=never)


def test_a_release_from_before_the_command_says_to_wait(tmp_path: Path) -> None:
    root = release(tmp_path)
    (root / PACKAGE / "runtime/ithildin/bundles.py").unlink()
    refused(bare(), "is from before this command. Wait", "--image", hub=Hub(root), typed=never)


def test_a_release_that_moves_while_the_person_types_is_refused() -> None:
    store = bare()

    def typed(prompt: str) -> str:
        put(store, release_pin_key(), {"digest": OTHER})
        return willing()(prompt)

    code, _, err = run(store, "--image", typed=typed)
    assert code == ithildin.REFUSED and "release moved while this command waited" in err
    assert PIN not in store.blobs and CHANGE not in store.blobs


# What it would strand


@pytest.mark.parametrize("state", ["Filled", "Acknowledged"])
def test_a_position_or_a_live_order_of_a_strategy_left_out_is_refused(
    drill: bytes, state: str
) -> None:
    store, sha = holding(stocked(), DRILL, state=state), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    said = f"holds a position or a live order of {DRILL}, and the choice does not run {DRILL}"
    refused(store, said, "--bundle", sha, typed=never)
    # A choice that still runs it is the way out.
    assert run(store, "--image")[0] == ithildin.DONE


def test_a_move_back_across_two_strategies_is_refused_by_the_one_that_holds(
    drill: bytes, bands: bytes
) -> None:
    store = holding(running(bands), "s01")
    put(store, bundle_key(sha256_of(drill)), drill)
    refused(store, "does not run s01", "--bundle", sha256_of(drill), typed=never)
    refused(store, "does not run s01", "--image", typed=never)


def test_a_new_model_of_the_same_strategy_is_taken_while_it_holds(
    drill: bytes, tmp_path: Path
) -> None:
    changed = drilled(tmp_path, **corrected())
    assert changed != drill
    store = holding(running(drill), "s00")
    assert run(store, "--folder", str(tmp_path))[0] == ithildin.DONE
    assert names(store) == sha256_of(changed)


def corrected() -> dict[str, str]:
    text = (ROOT / PACKAGE / "alpha/alternate.py").read_text()
    return {"models/alternate.py": text + "\n# corrected\n"}


def one_leg(root: Path) -> bytes:
    """The drill's example with GLD alone."""
    path = "strategies/s00.toml"
    text = files_of(DRILL)[path]
    fewer = re.sub(r"(?m)^USO = 0\n", "", text)
    fewer = re.sub(r"(?m)^instruments = .*$", 'instruments = ["GLD"]', fewer)
    assert fewer != text
    return drilled(root, **{path: fewer})


def test_an_instrument_the_choice_drops_is_refused(drill: bytes, tmp_path: Path) -> None:
    one_leg(tmp_path)
    store = holding(running(drill), "s00", instrument=USO)
    refused(store, "drops an instrument of s00", "--folder", str(tmp_path), typed=never)


def test_dropping_an_instrument_waits_for_the_close(drill: bytes, tmp_path: Path) -> None:
    fewer = one_leg(tmp_path)
    old, new = (bundles._judged(one, sha256_of(one)) for one in (drill, fewer))
    assert bundles._changes(old, new, ACCOUNTS["shadow1"])
    assert not bundles._changes(old, old, ACCOUNTS["shadow1"])


def sized(root: Path, most: int) -> bytes:
    """The drill's example whose one order and position of GLD are at most `most` shares."""
    return drilled(root, **settings("GLD = 1\n", f"GLD = {most}\n"))


def test_a_smaller_max_order_waits_for_the_close(tmp_path: Path) -> None:
    # The session's later decisions run the old choice, which could open more than the new closes.
    store = running(sized(tmp_path / "old", 5))
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    sized(tmp_path / "less", 2)
    said = "or a smaller max_order_qty, waits until the close"
    refused(store, said, "--folder", str(tmp_path / "less"), now=OPEN, typed=never)
    sized(tmp_path / "more", 6)
    assert run(store, "--folder", str(tmp_path / "more"), now=OPEN)[0] == ithildin.DONE


def test_a_limit_the_gate_weighs_at_a_price_is_named_and_not_judged(
    drill: bytes, tmp_path: Path
) -> None:
    store, said = holding(running(drill), "s00"), "cannot judge what the gate weighs"
    drilled(tmp_path, **settings("max_net = 2000", "max_net = 1999"))
    asked: list[str] = []
    out = io.StringIO()

    def typed(prompt: str) -> str:
        # It is said before the person answers.
        asked.append(out.getvalue())
        return willing()(prompt)

    code, printed, err = run(store, "--folder", str(tmp_path), typed=typed, out=out)
    assert (code, err) == (ithildin.DONE, "") and said in asked[0]
    for one in ("a tighter limit", "a larger stress record", "a later decision time", "order type"):
        assert one in asked[0]
    # A move to the image strands whatever a bundle's strategy holds, so nothing is left to compare.
    assert said not in run(running(drill), "--image")[1]
    # A bundle the store lost is the same choice again.
    lost = running(drill)
    del lost.blobs[bundle_key(sha256_of(drill))]
    drilled(tmp_path / "same")
    code, printed, _ = run(lost, "--folder", str(tmp_path / "same"))
    assert code == ithildin.DONE and said not in printed


@pytest.mark.parametrize("most", [4, 5])
def test_a_buy_and_a_sell_that_may_each_fill_alone_are_not_netted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, most: int
) -> None:
    # Two held, and a buy of four with one filled beside a sell of two, can come to five.
    live = {
        str(qty): SimpleNamespace(intent=planned(1, qty, GLD, "s00"), filled=Decimal(filled))
        for qty, filled in ((4, 1), (-2, 0))
    }
    book = SimpleNamespace(positions_by_strategy={"s00": {GLD: Decimal(2)}})
    view = SimpleNamespace(book=book, live=live, samples={}, sample_ends={})
    monkeypatch.setattr(bundles, "_view", lambda _: view)
    data = sized(tmp_path, most)
    choice, store = bundles._judged(data, sha256_of(data)), stocked()
    tools = SimpleNamespace(journal=lambda place: journal(store))
    if most == 5:
        bundles._journal(tools, ACCOUNTS["shadow1"], choice)
    else:
        with pytest.raises(bundles.Refused, match="sets a max_order_qty of s00 below it"):
            bundles._journal(tools, ACCOUNTS["shadow1"], choice)


@pytest.mark.parametrize(
    ("held", "live", "most", "taken"),
    [
        (3, None, 2, False),
        (3, None, 3, True),
        (-3, None, 2, False),
        # Its live order may fill or not, so the larger of the two answers has to be closed.
        (2, 1, 2, False),
        (2, 1, 3, True),
        (2, -2, 1, False),
        (2, -2, 2, True),
    ],
)
def test_a_max_order_below_what_is_held_is_refused(
    tmp_path: Path, held: int, live: int | None, most: int, taken: bool
) -> None:
    store = holding(running(sized(tmp_path / "old", 5)), "s00", held)
    if live is not None:
        order = planned(1, live, GLD, "s00", at=journals.AT + timedelta(days=1))
        book = journal(store)
        add(book, journals.read(), NOW)
        seq = add(book, journals.decision(order, at=journals.AT + timedelta(days=1)), NOW)
        for record in journals.route("Acknowledged", order, decided=seq, broker="b2"):
            add(book, record, NOW)
    sized(tmp_path / "new", most)
    choice = ("--folder", str(tmp_path / "new"))
    if taken:
        code, _, err = run(store, *choice)
        assert (code, err) == (ithildin.DONE, "")
    else:
        refused(store, "sets a max_order_qty of s00 below it", *choice, typed=never)


def test_a_contract_suites_live_order_strands_nothing(drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    book, at = journal(store), journals.AT + timedelta(seconds=4)
    first, order = planned(1, 1, GLD, DRILL), planned(1, 2, GLD, SUITE, at=at)
    add(book, journals.read(), NOW)
    decided = add(book, journals.decision(first), NOW)
    for record in journals.route("Abandoned", first, decided=decided):
        add(book, record, NOW)
    seq = add(book, SuiteEntry("shadow", "2026-10-01", at, decided, (order,), DRILL), NOW)
    for record in journals.route("Acknowledged", order, decided=seq, broker="b9"):
        add(book, record, NOW)
    assert book.view().live
    assert run(store, "--bundle", sha)[0] == ithildin.DONE


def test_a_position_of_a_strategy_no_choice_runs_holds_no_move_back(drill: bytes) -> None:
    # One the image retired halts every decision under any choice, so refusing would only leave
    # the environment with no pin at all.
    assert run(holding(bare(), "chan_bollinger"), "--image")[0] == ithildin.DONE
    held = holding(bare(), "chan_bollinger")
    put(held, bundle_key(sha256_of(drill)), drill)
    assert run(held, "--bundle", sha256_of(drill))[0] == ithildin.DONE
    # One of the image's own, or an id a bundle can hold, still has a choice that closes it.
    for strategy in ("s00", "s01"):
        refused(holding(bare(), strategy), f"does not run {strategy}", "--image", typed=never)


def test_a_pin_nothing_can_read_never_strands_what_its_bundle_held(drill: bytes) -> None:
    store = holding(running(drill), "s00")
    put(store, bundle_key(sha256_of(drill)), b"{}")
    refused(store, "does not run s00, so nothing would close it", "--image", typed=never)


def test_a_position_opened_while_the_person_types_is_seen(drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)

    def typed(prompt: str) -> str:
        if "moved" in prompt:
            return "moved"
        holding(store, DRILL)
        return "shadow"

    code, _, err = run(store, "--bundle", sha, typed=typed)
    assert code == ithildin.REFUSED and f"does not run {DRILL}" in err
    assert names(store) == "image" and CHANGE not in store.blobs


REGISTERED = toml(COMPLETE | {"strategy": "s00"})


def sampled(
    store: Memory, strategy: str = "s00", data: bytes = REGISTERED, path: str = "a" * 64
) -> int:
    """The journal's entry that opens `strategy`'s sample `mine` on the registration in `data`.

    `path` is the decision path it opened on.
    """
    sha, registered, day = "a" * 64, sha256_of(data), date(2026, 12, 7)
    entry = SampleOpenedEntry("mine", registered, strategy, path, day, b"{}", sha, BY)
    return add(journal(store), entry, NOW)


def test_a_book_that_halts_after_the_check_was_moved_still_says_to_set_it_back(
    bands: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, sha = stocked(), sha256_of(bands)
    put(store, bundle_key(sha), bands)

    class Disputed:
        @property
        def book(self) -> object:
            raise Halt("the fill f1 is in dispute")

    def typed(prompt: str) -> str:
        if "moved" in prompt:
            monkeypatch.setattr(bundles, "_view", lambda _: Disputed())
        return willing()(prompt)

    code, _, err = run(store, "--bundle", sha, typed=typed)
    assert code == ithildin.REFUSED and names(store) == "image"
    assert "shadow1's journal cannot be used: the fill f1 is in dispute" in err
    assert "dead-man check back to" in err


@pytest.mark.parametrize("holds", ["nothing", "other bytes"])
def test_a_sample_whose_registration_the_choice_lacks_is_refused(
    drill: bytes, tmp_path: Path, holds: str
) -> None:
    store = running(drill)
    sampled(store)
    other = {"registrations/mine.toml": (REGISTERED + b"# 2\n").decode()}
    drilled(tmp_path, **corrected(), **(other if holds == "other bytes" else {}))
    said = "opened the sample mine, and the choice holds no"
    refused(store, said, "--folder", str(tmp_path), typed=never)
    refused(store, said, "--image", typed=never)


def test_a_sample_whose_registration_the_choice_holds_is_taken(
    drill: bytes, tmp_path: Path
) -> None:
    store = running(drill)
    sampled(store, path=path_of(drill))
    drilled(tmp_path, **{"registrations/mine.toml": REGISTERED.decode()})
    code, _, err = run(store, "--folder", str(tmp_path))
    assert (code, err) == (ithildin.DONE, "")


def path_of(data: bytes, strategy: str = "s00") -> str:
    """The decision path of `strategy` in the bundle in `data`."""
    source = StrategySource(read_bundle(data, sha256_of(data)))
    return decision_path_version(*source.strategies([strategy]))


def ending(data: bytes) -> str:
    """A declared end of the sample whose registration is `data`."""
    end = {
        "format": 1, "registration": sha256_of(data), "cause": "owner_ended",
        "reason": "its model changes", "declared_on": date(2026, 12, 7),
    }  # fmt: skip
    return toml(end).decode()


def test_a_choice_that_moves_an_open_samples_decision_path_is_refused_unless_its_end_is_declared(
    drill: bytes, tmp_path: Path
) -> None:
    store = running(drill)
    sampled(store, path=path_of(drill))
    files = {"registrations/mine.toml": REGISTERED.decode()}
    folder = ("--folder", str(tmp_path))
    # `corrected` adds a comment, which moves no path. One more name does.
    model = {path: text + "MORE = 1\n" for path, text in corrected().items()}
    drilled(tmp_path, **model, **files)
    said = "which has not ended, and the choice changes the decision path of s00"
    refused(store, said, *folder, typed=never)
    # The same folder with the end declared beside the registration is taken.
    drilled(tmp_path, **model, **files, **{"registrations/mine.end.toml": ending(REGISTERED)})
    code, _, err = run(store, *folder)
    assert (code, err) == (ithildin.DONE, "")


def test_a_choice_that_drops_an_open_samples_strategy_is_refused(
    drill: bytes, tmp_path: Path
) -> None:
    """The other bundle holds the registration, so its bytes alone would let the move through."""
    store = running(drill)
    sampled(store, path=path_of(drill))
    made(tmp_path, "chan_bollinger", **{"registrations/mine.toml": REGISTERED.decode()})
    refused(store, "and the choice does not run s00", "--folder", str(tmp_path), typed=never)


def test_an_open_sample_of_the_images_holds_the_images_strategies(
    drill: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A public strategy's sample stops a move to a bundle, and never a repair of the image's."""
    name = ACCOUNTS["shadow1"].strategies[0]
    data = toml(COMPLETE | {"strategy": name})
    (tmp_path / "mine.toml").write_bytes(data)
    held = RegistrationFiles(tmp_path, {})
    monkeypatch.setattr(StrategySource, "registrations", property(lambda _: held))
    store = stocked()
    path = decision_path_version(*StrategySource().strategies([name]))
    sampled(store, name, data, path)
    put(store, bundle_key(sha256_of(drill)), drill)
    refused(store, f"does not run {name}", "--bundle", sha256_of(drill), typed=never)
    put(store, PIN, {"strategies": "nothing it can read"})
    assert run(store, "--image")[0] == ithildin.DONE


def test_a_sample_that_ended_binds_only_a_choice_that_still_runs_its_strategy(
    drill: bytes, tmp_path: Path
) -> None:
    store = running(drill)
    add(journal(store), SampleEndedEntry(sampled(store), "declared", "the owner's"), NOW)
    drilled(tmp_path, **corrected())
    said = "opened the sample mine, and the choice holds no"
    refused(store, said, "--folder", str(tmp_path), typed=never)
    # The image runs no s00, so the way back to it stays open.
    assert run(store, "--image")[0] == ithildin.DONE


def test_a_sample_that_ended_holds_no_decision_path(drill: bytes, tmp_path: Path) -> None:
    """The choice runs its strategy and holds its registration, and the path it opened on moved."""
    store = running(drill)
    add(journal(store), SampleEndedEntry(sampled(store), "declared", "the owner's"), NOW)
    drilled(tmp_path, **corrected(), **{"registrations/mine.toml": REGISTERED.decode()})
    code, _, err = run(store, "--folder", str(tmp_path))
    assert (code, err) == (ithildin.DONE, "")


# The hard caps


def test_caps_that_name_another_strategys_stress_record_are_refused(
    drill: bytes, tmp_path: Path
) -> None:
    other = "d" * 64
    text = made_record(tmp_path, other)
    store = stocked()
    put(store, bundle_key(sha256_of(text)), text)
    said = (
        "hard caps do not fit s00, .*stress_through and stress_move, hold stress_high at or above"
    )
    refused(store, said, "--bundle", sha256_of(text), typed=never)
    # And the other way, once the caps name the bundle's record.
    put(store, caps_key("shadow1"), caps_blob(replace(CAPS, stress_vintage=other), "shadow1"))
    assert run(store, "--bundle", sha256_of(text))[0] == ithildin.DONE
    refused(store, "do not fit drill_rest, .*of no record of drill_rest", "--image", typed=never)


def test_a_held_position_is_named_before_caps_that_do_not_fit(tmp_path: Path) -> None:
    # Moving the caps first would halt the strategy that has the position to close.
    made_record(tmp_path, "d" * 64)
    store = holding(stocked(), DRILL)
    refused(store, f"does not run {DRILL}", "--folder", str(tmp_path), typed=never)


def made_record(root: Path, vintage: str) -> bytes:
    record = record_of(DRILL, "s00").replace(VINTAGE, vintage)
    return drilled(root, **{"reference/stress_moves.toml": record})


def test_an_account_with_no_caps_or_unreadable_caps_is_refused() -> None:
    store = bare()
    put(store, caps_key("shadow1"), b"{")
    refused(store, "shadow1's hard caps cannot be used", "--image", typed=never)
    del store.blobs[caps_key("shadow1")]
    refused(store, "caps.json is not stored", "--image", typed=never)


# The dead-man check


def test_a_change_of_the_dead_man_cron_prints_both_and_waits_for_the_word(bands: bytes) -> None:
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
    assert asked == ["Type shadow to go on: ", "Type moved once it is set: "]
    before = dict(store.blobs)
    code, _, err = run(store, "--image", typed=lambda _: "shadow")
    assert code == ithildin.REFUSED and "moved was not typed" in err
    assert store.blobs == before


@pytest.mark.parametrize(
    ("after", "at"),
    [
        ("refused", ""), ("mistyped", ""), ("too late", ""), ("no answer", "record"),
        ("no answer", "pin"), ("stopped", "record"), ("stopped", "pin"),
    ],
)  # fmt: skip
def test_a_move_that_fails_after_the_check_was_moved_says_what_to_set_it_back_to(
    bands: bytes, after: str, at: str
) -> None:
    store, sha = stocked(Faulty()), sha256_of(bands)
    clock, creates = [WAITS - timedelta(minutes=1)], store.create
    put(store, bundle_key(sha), bands)
    if after in ("no answer", "stopped"):
        gone = StoreUnavailable("k", "no answer") if after == "no answer" else KeyboardInterrupt()
        store.key, store.error = PIN if at == "pin" else pin_change_key(clock[0]), gone

    def slow(*a: object) -> str:
        if after == "too late":
            clock[0] = WAITS
        return creates(*a)

    store.create = slow

    def typed(prompt: str) -> str:
        if "moved" in prompt and after == "refused":
            holding(store, DRILL)
        if "moved" in prompt and after == "mistyped":
            return "Moved"
        return willing()(prompt)

    code, _, err = run(store, "--bundle", sha, typed=typed, now=lambda: clock[0])
    refusals = ("refused", "mistyped", "too late")
    assert code == (ithildin.REFUSED if after in refusals else ithildin.UNREACHABLE)
    old = ENVIRONMENTS["shadow"].deployment.check_cron
    assert "Unless the move is finished at once, set" in err
    assert "for as long as the pin names the image's strategies" in err
    assert f"set shadow1's dead-man check back to `{old}` on healthchecks.io" in err
    assert names(store) == "image"


def test_an_old_choice_nothing_can_read_gives_no_times_to_set_back() -> None:
    store = stocked()
    put(store, PIN, b"{")
    code, _, err = run(store, "--image", typed=lambda _: "shadow")
    assert code == ithildin.REFUSED
    assert err.endswith("moved was not typed, so nothing was written\n")


def test_a_bundle_no_one_cron_fits_is_refused(tmp_path: Path) -> None:
    made(tmp_path)
    said = "dead-man check cannot follow the choice: its times fit no one cron expression\\n"
    refused(stocked(), said, "--folder", str(tmp_path), typed=never)


# The hours


STARTS = datetime(2026, 12, 30, 14, 0, tzinfo=UTC)
WAITS = STARTS - timedelta(minutes=15)


@pytest.mark.parametrize("planned", [True, False])
def test_a_change_waits_from_just_before_the_runs_start_to_the_close(
    drill: bytes, planned: bool
) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    if planned:
        put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    else:
        early = Memory(dict(store.blobs))
        code, out, _ = run(early, "--bundle", sha, now=WAITS - timedelta(seconds=1))
        assert code == ithildin.DONE and "The session of 2026-12-30 takes it" in out
    said = "the run of 2026-12-30 has started or is about to, .* until the close at 21:00 UTC"
    for at in (WAITS, OPEN, CLOSE - timedelta(seconds=1)):
        refused(store, said, "--bundle", sha, now=at, typed=never)
    code, out, _ = run(store, "--bundle", sha, now=CLOSE)
    assert code == ithildin.DONE and "The session of 2026-12-31 takes it" in out


def test_a_plan_stored_before_that_holds_a_change_too(drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    at = WAITS - timedelta(minutes=5)
    refused(
        store,
        "the run of 2026-12-30 has started or is about to",
        "--bundle",
        sha,
        now=at,
        typed=never,
    )


def test_an_old_choice_whose_limits_cannot_be_read_counts_as_a_change(
    drill: bytes, tmp_path: Path
) -> None:
    drilled(tmp_path, **settings("loss_stop = 200", "loss_stop = -1"))
    data = bundles.build_bundle(tmp_path)
    old, new = (bundles._judged(one, sha256_of(one)) for one in (data, drill))
    assert bundles._changes(old, new, ACCOUNTS["shadow1"])


def test_a_corrected_choice_of_the_same_strategies_goes_through_during_a_session(
    drill: bytes, tmp_path: Path
) -> None:
    store = running(drill)
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    drilled(tmp_path, **corrected())
    code, out, err = run(store, "--folder", str(tmp_path), now=OPEN)
    assert (code, err) == (ithildin.DONE, "")
    assert "The session of 2026-12-31 takes it" in out


def test_new_decision_times_wait_for_the_close(drill: bytes, tmp_path: Path) -> None:
    store = running(drill)
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    table = files_of(DRILL)["table.toml"].replace(", 'close-20'", "").replace("10:20", "10:40")
    made(tmp_path, **{"table.toml": table})
    said = "decision times, or a smaller max_order_qty, waits until the close"
    refused(store, said, "--folder", str(tmp_path), now=OPEN, typed=never)


@pytest.mark.parametrize("fault", ["refused", "not stored", "no pin", "names nothing"])
def test_a_pin_a_run_halts_on_is_repaired_while_the_run_starts(drill: bytes, fault: str) -> None:
    store, sha = running(drill), sha256_of(drill)
    if fault == "refused":
        put(store, bundle_key(sha), b"{}")
    elif fault == "not stored":
        del store.blobs[bundle_key(sha)]
    elif fault == "no pin":
        del store.blobs[PIN]
    else:
        put(store, PIN, b"{")
    code, out, err = run(store, "--image", now=STARTS + timedelta(minutes=1))
    assert (code, err, names(store)) == (ithildin.DONE, "", "image")
    # What it ran is not known, so the check's old times are not either.
    assert "a time that could not be read" in out
    assert "from the session of 2026-12-30, if its start runs again, because" in out
    assert out.endswith(
        "so it takes this choice only if its start runs again. Its plan says which it runs, by the "
        "bundle it names, or by naming none where it runs the image's\n"
    )
    named = sha if fault in ("refused", "not stored") else None
    change = pin_change_key(STARTS + timedelta(minutes=1))
    assert json.loads(store.blobs[change])["replaced_strategies"] == named
    # Once a plan is stored, its strategies can trade, so a change waits again.
    put(store, PIN, b"{")
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    refused(
        store, "the run of 2026-12-30 has started or is about to", "--image", now=OPEN, typed=never
    )


def test_a_corrected_choice_goes_through_while_a_run_starts(drill: bytes, tmp_path: Path) -> None:
    drilled(tmp_path, **corrected())
    for at, sure in ((STARTS - timedelta(seconds=1), True), (STARTS, False)):
        code, out, err = run(running(drill), "--folder", str(tmp_path), now=at)
        assert (code, err) == (ithildin.DONE, "")
        assert ("The session of 2026-12-30 takes it\n" in out) is sure
        assert ("takes this choice only if its start runs again. Its plan" in out) is not sure
        assert ("from the session of 2026-12-30, if its start runs again" in out) is not sure


def test_a_plan_stored_while_the_person_types_is_refused(drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    clock = [WAITS - timedelta(minutes=1)]

    def typed(prompt: str) -> str:
        if "moved" in prompt:
            return "moved"
        put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
        clock[0] = OPEN
        return "shadow"

    code, _, err = run(store, "--bundle", sha, typed=typed, now=lambda: clock[0])
    assert (
        code == ithildin.REFUSED
        and "decision times, or a smaller max_order_qty, waits until the close" in err
    )
    assert names(store) == "image"


def test_a_corrected_choice_passes_a_plan_stored_while_the_person_types(
    drill: bytes, tmp_path: Path
) -> None:
    drilled(tmp_path, **corrected())
    store = running(drill)

    def typed(prompt: str) -> str:
        put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
        return "shadow"

    code, out, err = run(store, "--folder", str(tmp_path), typed=typed, now=STARTS)
    assert (code, err) == (ithildin.DONE, "")
    assert "The session of 2026-12-31 takes it\n" in out


def test_the_hour_a_run_starts_at_is_the_hosts_own() -> None:
    assert SESSION_TIMER == bundles._RUN_STARTS


@pytest.mark.parametrize("late", [True, False])
def test_the_hours_are_read_again_just_before_the_pin_moves(drill: bytes, late: bool) -> None:
    # A slow write, or a laptop that slept through one, must not move the pin under a run.
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    clock, creates = [WAITS - timedelta(minutes=1)], store.create

    def slow(*a: object) -> str:
        clock[0] = WAITS - timedelta(seconds=0 if late else 1)
        return creates(*a)

    store.create = slow
    code, out, err = run(store, "--bundle", sha, now=lambda: clock[0])
    if late:
        assert code == ithildin.REFUSED and "has started or is about to" in err
    else:
        assert (code, err) == (ithildin.DONE, "") and "The session of 2026-12-30 takes it\n" in out
    assert (names(store) == sha) is not late


@pytest.mark.parametrize("late", [True, False])
def test_a_corrected_choice_whose_write_ends_after_the_run_started_is_said(
    drill: bytes, tmp_path: Path, late: bool
) -> None:
    store = running(drill)
    drilled(tmp_path, **corrected())
    clock, replaces = [WAITS], store.replace_if_match

    def slow(*a: object) -> str:
        clock[0] = STARTS - timedelta(seconds=0 if late else 1)
        return replaces(*a)

    store.replace_if_match = slow
    code, out, err = run(store, "--folder", str(tmp_path), now=lambda: clock[0])
    assert (code, err) == (ithildin.DONE, "")
    assert ("The session of 2026-12-30 takes it\n" in out) is not late
    assert ("takes this choice only if its start runs again. Its plan" in out) is late


def test_a_command_left_waiting_past_the_close_reads_everything_again(drill: bytes) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    before, clock = dict(store.blobs), [WAITS - timedelta(minutes=1)]

    def typed(prompt: str) -> str:
        clock[0] = CLOSE
        return willing()(prompt)

    code, _, err = run(store, "--bundle", sha, typed=typed, now=lambda: clock[0])
    assert code == ithildin.REFUSED and "the session of 2026-12-30 no longer takes it" in err
    assert store.blobs == before


def test_the_session_that_takes_the_pin_skips_a_holiday() -> None:
    friday = datetime(2027, 1, 1, 15, 0, tzinfo=UTC)
    code, out, _ = run(bare(), "--image", now=friday)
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
    drill: bytes, tmp_path: Path, at: str, stop: BaseException, lands: bool, held: str
) -> None:
    drilled(tmp_path)
    sha = sha256_of(drill)
    store = stocked(Faulty())
    if held == "no pin":
        del store.blobs[PIN]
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


def test_a_bundle_the_pin_names_and_the_store_lost_is_stored_again(
    drill: bytes, tmp_path: Path
) -> None:
    drilled(tmp_path)
    store, sha = running(drill), sha256_of(drill)
    del store.blobs[bundle_key(sha)]
    # The day's run halted on the missing bundle, so the day needs its start again.
    lost = Memory(dict(store.blobs))
    out = run(lost, "--folder", str(tmp_path), now=STARTS + timedelta(minutes=1))[1]
    assert "takes this choice only if its start runs again. Its plan" in out
    # It changes nothing the environment runs, so it waits for no close and moves no check.
    put(store, plan_key("shadow", NEXT.isoformat()), b"{}")
    code, out, _ = run(store, "--folder", str(tmp_path), now=OPEN)
    assert code == ithildin.DONE and "dead-man check" not in out
    assert (names(store), store.blobs[bundle_key(sha)]) == (sha, drill)


@pytest.mark.parametrize("when", ["typing", "between the two reads"])
def test_a_pin_moved_after_it_was_read_is_never_written_over(drill: bytes, when: str) -> None:
    store, sha = stocked(), sha256_of(drill)
    put(store, bundle_key(sha), drill)
    theirs = {"strategies": "e" * 64}

    def typed(prompt: str) -> str:
        if when == "typing":
            put(store, PIN, theirs)
        return willing()(prompt)

    if when != "typing":
        left = [1]
        for name in ("get", "head"):
            real = getattr(store, name)

            def read(key: str, real=real):
                found = real(key)
                if key == PIN and left:
                    left.clear()
                    put(store, PIN, theirs)
                return found

            setattr(store, name, read)
    code, _, err = run(store, "--bundle", sha, typed=typed)
    assert code != ithildin.DONE and names(store) == "e" * 64, err


def test_another_writer_after_a_check_was_moved_says_to_set_it_again(bands: bytes) -> None:
    store, sha = stocked(), sha256_of(bands)
    put(store, bundle_key(sha), bands)
    replaces = store.replace_if_match

    def moves(*a: object) -> str:
        tag = replaces(*a)
        put(store, PIN, {"strategies": "image"})
        return tag

    store.replace_if_match = moves
    code, _, err = run(store, "--bundle", sha)
    assert code == ithildin.REFUSED and "another writer moved the pin to the image's" in err
    assert "Run this command for the choice the pin names now" in err
    code, out, _ = run(store, "--image", now=NOW + timedelta(minutes=1))
    old = ENVIRONMENTS["shadow"].deployment.check_cron
    assert code == ithildin.DONE and f"dead-man check has to be set to `{old}`" in out


@pytest.mark.parametrize("after", ["moved again", "not read", "stopped"])
def test_a_pin_that_cannot_be_read_back_as_written_is_said(after: str) -> None:
    store = bare()
    create, get, down = store.create, store.get, []

    def creates(key: str, data: bytes, sha256: str) -> str:
        tag = create(key, data, sha256)
        if key == PIN and after == "moved again":
            put(store, PIN, {"strategies": "e" * 64})
        elif key == PIN:
            down.append(1)
        return tag

    def gets(key: str) -> bytes:
        if key == PIN and down:
            raise (
                StoreUnavailable(key, "503 SlowDown") if after == "not read" else KeyboardInterrupt
            )
        return get(key)

    store.create, store.get = creates, gets
    code, _, err = run(store, "--image")
    if after == "moved again":
        assert code == ithildin.REFUSED and "another writer moved the pin to the bundle" in err
    else:
        said = "the pin moved, but reading" if after == "not read" else "once the pin had moved"
        assert code == ithildin.UNREACHABLE and said in err
        assert "Run the same command again, which finishes the move" in err


def test_a_pin_another_writer_moved_is_never_written_over(bands: bytes) -> None:
    store, sha = stocked(), sha256_of(bands)
    put(store, PIN, {"strategies": "image"})
    put(store, bundle_key(sha), bands)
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
    assert "Its record under release/changes/ says who" in err and "Run the same command" not in err
    # The old times are not the other writer's either.
    assert "dead-man check back" not in err
    assert names(store) == "e" * 64


def test_a_first_pin_another_writer_stored_is_never_written_over(drill: bytes) -> None:
    store, sha = bare(), sha256_of(drill)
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
    store = bare(Faulty())
    store.key, store.error = PIN, StoreUnavailable(PIN, "403 AccessDenied")
    code, _, err = run(store, "--image")
    assert code == ithildin.REFUSED
    assert "the store refused this login" in err and "the owner's alone" in err


@pytest.mark.parametrize("key", [PIN, caps_key("shadow1"), plan_key("shadow", "2026-12-30")])
def test_a_read_nothing_answered_ends_unreached_and_writes_nothing(key: str) -> None:
    store = bare()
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


# What paper asks of shadow

RAN = datetime(2026, 12, 28, 20, 40, tzinfo=UTC)


def shadowed(data: bytes, *sessions: dict) -> Memory:
    """Shadow's store after these sessions on the bundle in `data`, each a day before the last."""
    shadow = Memory()
    for back, how in enumerate(sessions):
        at = RAN - timedelta(days=(0, 4, 5, 6)[back])
        write_session(
            shadow,  # type: ignore[arg-type]
            at.date().isoformat(),
            at,
            **{"bundle": sha256_of(data), "sent": True, **how},
        )
    return shadow


def papers(data: bytes) -> Memory:
    store = stocked(environment="paper")
    put(store, bundle_key(sha256_of(data)), data)
    return store


def test_paper_takes_a_bundle_shadow_ran_well(drill: bytes) -> None:
    # An older session on it differed, which the newer one answers.
    shadow, store = shadowed(drill, {}, {"end": Compared.DIFFERS}), papers(drill)
    sha = sha256_of(drill)
    code, out, err = run(store, "--bundle", sha, environment="paper", shadow=shadow)
    assert (code, err, names(store)) == (ithildin.DONE, "", sha)
    assert f"shadow ran the bundle {sha} well in its session of 2026-12-28" in out
    assert "where 1 of 1 decisions ran with no stage halted" in out


def test_a_session_of_no_decision_says_nothing_of_a_bundle(drill: bytes) -> None:
    """A market holiday's session holds none, and never stands between paper and a good one."""
    sha = sha256_of(drill)
    shadow = shadowed(drill, {"no_decisions": True}, {})
    code, out, _ = run(papers(drill), "--bundle", sha, environment="paper", shadow=shadow)
    assert code == ithildin.DONE and "well in its session of 2026-12-24" in out


@pytest.mark.parametrize(
    "how",
    [
        {"end": Compared.DIFFERS},
        {"end": Compared.UNCOMPARED},
        {"no_replay": True},
        {"halted": True},
        {"lost_run": True},
        {"halted_run": True},
        {"lost_run": True, "end": Compared.DIFFERS},
    ],
)
def test_an_older_good_session_never_hides_a_newer_bad_one(drill: bytes, how: dict) -> None:
    said = "shadow's newest session on this one does not show that. 2026-12-28: "
    shadow = shadowed(drill, how, {})
    sha = sha256_of(drill)
    refused(papers(drill), said, "--bundle", sha, environment="paper", shadow=shadow, typed=never)


@pytest.mark.parametrize("how", [{"halted": True, "halted_run": True}, {"lost_run": True}])
def test_a_session_under_way_decides_before_an_older_good_one(
    drill: bytes, tmp_path: Path, how: dict
) -> None:
    """Shadow may have halted on it already this morning, and has shown nothing yet.

    A corrected model moves at any hour, so only what shadow showed stands in its way here.
    """
    fixed = drilled(tmp_path, **corrected())
    sha, midday = sha256_of(fixed), RAN.replace(hour=17)
    store, shadow = papers(fixed), shadowed(fixed, how, {})
    put(store, bundle_key(sha256_of(drill)), drill)
    put(store, PIN, {"strategies": sha256_of(drill)})
    code, out, _ = run(
        store, "--bundle", sha, environment="paper", shadow=shadowed(fixed, {}, {}), now=midday
    )
    assert code == ithildin.DONE, "the same move where today's session had already ended well"
    put(store, PIN, {"strategies": sha256_of(drill)})
    refused(
        store,
        "2026-12-28: it has not finished. Where it ran today, try again once",
        "--bundle",
        sha,
        environment="paper",
        shadow=shadow,
        typed=never,
        now=midday,
    )


def test_a_session_of_shadows_that_starts_while_the_person_types_is_read(
    drill: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixed = drilled(tmp_path, **corrected())
    sha, store, shadow = sha256_of(fixed), papers(fixed), Memory()
    put(store, bundle_key(sha256_of(drill)), drill)
    put(store, PIN, {"strategies": sha256_of(drill)})
    at = RAN - timedelta(days=4)
    write_session(shadow, at.date().isoformat(), at, bundle=sha, sent=True)  # type: ignore[arg-type]

    live = ReadOnly(shadow.blobs)
    monkeypatch.setitem(globals(), "_only", lambda *_: live)

    def types(prompt: str) -> str:
        live.blobs.update(shadowed(fixed, {"lost_run": True}).blobs)
        return "paper"

    midday = RAN.replace(hour=17)
    refused(
        store, "2026-12-28: it has not finished", "--bundle", sha,
        environment="paper", shadow=shadow, typed=types, now=midday,
    )  # fmt: skip


def test_the_count_said_is_of_the_decisions_that_ran_with_no_stage_halted(drill: bytes) -> None:
    sha, shadow = sha256_of(drill), Memory()
    run_, first = RAN.date().isoformat(), RAN - timedelta(minutes=40)
    write_session(shadow, run_, first, bundle=sha, sent=False)  # type: ignore[arg-type]
    halted = dict(shadow.blobs)
    shadow = shadowed(drill, {"earlier": (first,)})
    for key, held in halted.items():
        shadow.blobs.setdefault(key, held)
    shadow._keys = sorted(shadow.blobs)
    code, out, _ = run(papers(drill), "--bundle", sha, environment="paper", shadow=shadow)
    assert code == ithildin.DONE and "where 1 of 2 decisions ran with no stage halted" in out


def test_the_release_shadow_ran_it_on_is_said_where_it_is_not_papers(drill: bytes) -> None:
    sha = sha256_of(drill)
    for release, differs in ((DIGEST, False), (OTHER, True)):
        shadow = shadowed(drill, {"release": release})
        code, out, _ = run(papers(drill), "--bundle", sha, environment="paper", shadow=shadow)
        assert code == ithildin.DONE
        said = f"that session ran on {release}, and paper's pin names {DIGEST}, so shadow has not"
        assert (said in out) == differs


def test_paper_looks_back_60_sessions_of_shadows(drill: bytes) -> None:
    sessions, sha = load_sessions().sessions, sha256_of(drill)
    closed = sorted(day for day, one in sessions.items() if one.close <= NOW)
    for back, taken in ((60, True), (61, False)):
        day, shadow = closed[-back], Memory()
        at = sessions[day].close - timedelta(minutes=20)
        write_session(shadow, day.isoformat(), at, bundle=sha, sent=True)  # type: ignore[arg-type]
        code, _, err = run(papers(drill), "--bundle", sha, environment="paper", shadow=shadow)
        assert (code == ithildin.DONE) == taken
        assert taken or "none of shadow's last 60 sessions ran a decision on this one" in err


@pytest.mark.parametrize(
    ("how", "said"),
    [
        ({"lost_run": True}, "2026-12-28: it has not finished"),
        ({"halted_run": True}, "2026-12-28: it has not finished"),
        ({"no_decisions": True}, "none of shadow's last 60 sessions ran a decision on this one"),
        ({"sent": None}, "2026-12-28: no decision of it ran with no stage halted"),
        ({"sent": False}, "2026-12-28: no decision of it ran with no stage halted"),
        ({"halted": True}, "2026-12-28: no decision of it ran with no stage halted"),
        ({"no_replay": True}, "2026-12-28: it stored no comparison with a replay"),
        ({"replay_halted": True}, "2026-12-28: no decision of it ran with no stage halted"),
        ({"replay_sha": "0" * 64}, "2026-12-28: it stored no comparison with a replay"),
        ({"end": Compared.DIFFERS}, "does not match on every decision"),
        ({"end": Compared.UNCOMPARED}, "does not match on every decision"),
        # The image's strategies, or another bundle, say nothing of this one.
        (
            {"bundle": None},
            "none of shadow's last 60 sessions ran a decision on this one. Give it to shadow",
        ),
        (
            {"bundle": "e" * 64},
            "none of shadow's last 60 sessions ran a decision on this one. Give it to",
        ),
        ({"no_plan": True}, "none of shadow's last 60 sessions ran a decision on this one"),
    ],
)
def test_paper_refuses_a_bundle_shadow_has_not_run_well(drill: bytes, how: dict, said: str) -> None:
    refused(
        papers(drill),
        re.escape(said),
        "--bundle",
        sha256_of(drill),
        environment="paper",
        shadow=shadowed(drill, how),
        typed=never,
    )


def test_a_plan_of_shadows_this_checkout_cannot_read_refuses_what_it_may_hide(
    drill: bytes,
) -> None:
    sha = sha256_of(drill)
    said = "read shadow's plan of 2026-12-28, which may name this one. Paper takes a bundle again"
    for sessions in (({}, {}), ({},)):
        shadow = shadowed(drill, *sessions)
        put(shadow, plan_key("shadow", RAN.date().isoformat()), b"{}")
        refused(
            papers(drill), said, "--bundle", sha, environment="paper", shadow=shadow, typed=never
        )
    # One older than the session that decides hides nothing.
    shadow = shadowed(drill, {}, {})
    put(shadow, plan_key("shadow", "2026-12-24"), b"{}")
    code, out, _ = run(papers(drill), "--bundle", sha, environment="paper", shadow=shadow)
    assert code == ithildin.DONE and "well in its session of 2026-12-28" in out


def test_a_store_of_shadows_that_does_not_answer_moves_nothing(drill: bytes) -> None:
    store = papers(drill)
    before = dict(store.blobs)

    class Down(Memory):
        def get(self, key: str) -> bytes:
            raise StoreUnavailable("503 SlowDown", "unavailable")

    tools = Tools(store, lambda: BY, Hub(), lambda: NOW, writer=WRITER)
    out, err = io.StringIO(), io.StringIO()
    argv = ["bundle", "set", "--environment", "paper", "--bundle", sha256_of(drill)]
    code = ithildin.main(
        [*argv, "--reason", "the drill"],
        tools=lambda place: tools,
        readers=lambda place: replace(tools, store=Down()),
        ask=never,
        out=out,
        err=err,
    )
    assert code not in (ithildin.DONE, ithildin.REFUSED) and store.blobs == before
    assert "shadow's plan of" in err.getvalue()


def test_the_images_strategies_ask_nothing_of_shadow(drill: bytes) -> None:
    store, sha = papers(drill), sha256_of(drill)
    put(store, PIN, {"strategies": sha})
    # `run` gives no store of shadow's, so a read of it would raise.
    assert run(store, "--image", environment="paper")[0] == ithildin.DONE
    assert names(store) == "image"


@pytest.mark.parametrize("inside", ["", "a/folder", "src/ithildinruntime/strategies"])
def test_a_folder_inside_a_checkout_is_refused(tmp_path: Path, inside: str) -> None:
    """Its files are one commit away from public, and a public strategy is copied or traded on."""
    checkout = tmp_path / "checkout"
    (checkout / PACKAGE).mkdir(parents=True)
    folder = checkout / inside
    folder.mkdir(parents=True, exist_ok=True)
    drilled(folder)
    said = "inside a checkout of this repository, whose files are one commit away from public"
    refused(stocked(), said, "--folder", str(folder), typed=never)
    # A link from outside the checkout leads to the same files.
    link = tmp_path / "link"
    link.symlink_to(folder, target_is_directory=True)
    refused(stocked(), said, "--folder", str(link), typed=never)
