"""What an account runs, as `ithildin`'s commands read it where a strategy bundle may run.

Each bundle here is `tests/support/bundles.py`'s example of a public strategy under a listed
id, `s00` for the drill and `s01` for `chan_bollinger`, so nothing here is a private one's.
"""

from __future__ import annotations

import hashlib
import io
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from ithildinruntime.core import (
    BUNDLE_PLAN_FORMAT,
    PLAN_FORMAT,
    BundlePlan,
    InstrumentId,
    Mode,
    Plan,
    PlanDecision,
    StoreUnavailable,
    bundle_key,
    bundle_pin_key,
    encode,
    kill_switch_key,
    off_switch_key,
    plan_key,
    release_pin_key,
    run_stop_key,
)
from ithildinruntime.journal import Journal, OutsideFillEntry, StrategyOffEntry, StrategyOnEntry
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import running
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.health import account_health
from ithildinruntime.runtime.ithildin.release_check import Unreachable
from tests.support import bundles
from tests.support.journals import (
    BY,
    GLD,
    Memory,
    add,
    bring_in,
    decision,
    fill,
    planned,
    read,
    route,
    unmatched_fill,
)
from tests.test_ithildin import COMMIT, DIGEST, NAME, NOW, WRITER, Hub, put
from tests.test_ithildin_reads import SHADOW, Failing, run_on
from tests.test_ithildin_reads import run as reading
from tests.test_ithildin_switches import persons, ready, run

IMAGE, DRILL, OTHER = "drill_rest", "s00", "s01"
TODAY = NOW.date().isoformat()
PULL = f"ithildin switch pull --account {NAME}"


@pytest.fixture(scope="module")
def drill(tmp_path_factory) -> bytes:
    """A bundle that runs `s00` alone."""
    return bundles.made(tmp_path_factory.mktemp("drill"), "drill_rest")


@pytest.fixture(scope="module")
def other(tmp_path_factory) -> bytes:
    """A bundle that runs `s01` alone."""
    return bundles.made(tmp_path_factory.mktemp("other"), "chan_bollinger")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pin(store: Memory, data: bytes | None, stored: bool = True) -> None:
    """Pin a bundle, stored or not, or the image's strategies where `data` is `None`."""
    name = "image" if data is None else sha(data)
    put(store, bundle_pin_key(), json.dumps({"strategies": name}).encode())
    if data is not None and stored:
        put(store, bundle_key(name), data)


def plan(
    store: Memory, *names: str, bundle: bytes | None = None, run: str = TODAY, stopped: bool = False
) -> None:
    """The plan of `run`, with one decision of `names` or, with none, a holiday's of no decision."""
    decisions = (PlanDecision(NOW, names),) if names else ()
    made = Plan(PLAN_FORMAT, "shadow", run, Mode.SHADOW, DIGEST, decisions, ())
    if bundle is not None:
        made = BundlePlan(**{**vars(made), "format": BUNDLE_PLAN_FORMAT, "bundle": sha(bundle)})
    put(store, plan_key("shadow", run), encode(made))
    if stopped:
        put(store, run_stop_key("shadow", run), b"{}")


def world(data: bytes | None = None, stored: bool = True) -> Memory:
    store = ready()
    pin(store, data, stored)
    return store


def switch(store, way: str, name: str, **given):
    argv = ("strategy", way, "--account", NAME, "--strategy", name, "--reason", "why")
    return run(store, *argv, **given)


def stops(store) -> list[str]:
    return [one.strategy for one in persons(store) if isinstance(one, StrategyOffEntry)]


def unreadable(store: Memory, *gets: str, lists: tuple[str, ...] = ()) -> Failing:
    """`store` with some reads failing and its writes landing, as a reading store's do not."""

    class Half(Failing):
        create = Memory.create
        replace_if_match = Memory.replace_if_match
        delete_if_match = Memory.delete_if_match

    return Half(store.blobs, "503 SlowDown", gets=gets, lists=lists)


# strategy off


def test_a_switch_off_of_a_bundles_strategy_stops_it_and_journals_it(drill: bytes) -> None:
    store = world(drill)
    code, out, err = switch(store, "off", DRILL)
    assert (code, err) == (ithildin.DONE, "")
    assert f"{DRILL} is switched off on {NAME}, since the next session names it" in out
    assert off_switch_key(NAME, DRILL) in store.blobs and stops(store) == [DRILL]


def test_the_switch_is_written_before_anything_says_what_the_account_runs(drill: bytes) -> None:
    store, order = world(drill), []

    class Ordered(Memory):
        def create(self, key, data, sha256):
            order.append(key)
            return super().create(key, data, sha256)

        def get(self, key):
            order.append(key)
            return super().get(key)

        def list(self, prefix, after):
            order.append(prefix)
            return super().list(prefix, after)

    assert switch(Ordered(store.blobs), "off", DRILL)[0] == ithildin.DONE
    assert order[0] == off_switch_key(NAME, DRILL) and bundle_pin_key() in order


@pytest.mark.parametrize("way", ["image", "bundle"])
def test_a_mistyped_name_stops_nothing_and_says_so_with_a_code_of_its_own(
    way: str, drill: bytes
) -> None:
    store = world(drill if way == "bundle" else None)
    runs = DRILL if way == "bundle" else IMAGE
    code, out, err = switch(store, "off", "s0O")
    assert code == ithildin.NOTHING == 5
    assert "no strategy was stopped" in err and PULL in err and f"runs or holds {runs}" in err
    assert "switched off" not in out + err
    # The switch stays and is journaled, so a reader finds who stored it and may remove it.
    assert off_switch_key(NAME, "s0O") in store.blobs and stops(store) == ["s0O"]
    assert f"ithildin strategy on --account {NAME} --strategy s0O" in err


def test_a_name_none_confirms_with_a_source_unread_is_not_known(drill: bytes) -> None:
    store = world(drill, stored=False)
    code, out, err = switch(store, "off", DRILL)
    assert code == ithildin.UNSURE == 6
    assert f"whether {NAME} runs or holds {DRILL} is not known" in err and PULL in err
    assert f"no bundle is stored at {bundle_key(sha(drill))}" in err
    assert "no strategy was stopped" not in err and "switched off" not in out + err
    assert off_switch_key(NAME, DRILL) in store.blobs and stops(store) == [DRILL]


@pytest.mark.parametrize("missing", ["pin", "bundle", "runs", "plan", "journal"])
def test_each_place_that_cannot_be_read_leaves_a_name_unconfirmed(
    missing: str, drill: bytes, other: bytes
) -> None:
    store = world(drill)
    plan(store, DRILL, bundle=drill)
    fails = {
        "pin": (bundle_pin_key(),),
        "bundle": (bundle_key(sha(drill)),),
        "plan": (plan_key("shadow", TODAY),),
    }.get(missing, ())
    lists = {"runs": ("runs/shadow/",), "journal": (f"journal/{NAME}/",)}.get(missing, ())
    code, _, err = switch(unreadable(store, *fails, lists=lists), "off", OTHER)
    assert code == ithildin.UNSURE and "503 SlowDown" in err


def test_one_match_is_enough_whatever_else_is_unread(drill: bytes) -> None:
    store = world(drill, stored=False)
    plan(store, DRILL, bundle=drill)
    code, out, _ = switch(store, "off", DRILL)
    assert code == ithildin.DONE and f"since the run of {TODAY} names it" in out


def test_a_name_only_the_running_sessions_plan_holds_is_stopped_after_the_pin_moved(
    drill: bytes, other: bytes
) -> None:
    store = world(other)
    plan(store, DRILL, bundle=drill)
    code, out, _ = switch(store, "off", DRILL)
    assert code == ithildin.DONE and f"since the run of {TODAY} names it" in out


def test_a_plan_of_a_session_that_ended_names_nothing(drill: bytes, other: bytes) -> None:
    store = world(other)
    plan(store, DRILL, bundle=drill, stopped=True)
    assert switch(store, "off", DRILL)[0] == ithildin.NOTHING


def test_a_holidays_plan_answers_nothing_and_the_pin_still_does(drill: bytes) -> None:
    store = world(drill)
    plan(store, bundle=drill)
    assert switch(store, "off", DRILL)[0] == ithildin.DONE
    # With the bundle gone the holiday's plan confirms no name, and does not say one is wrong.
    store = world(drill, stored=False)
    plan(store, bundle=drill)
    assert switch(store, "off", DRILL)[0] == ithildin.UNSURE


def test_a_strategy_only_the_journal_holds_is_stopped(other: bytes) -> None:
    store = world(other)
    journal, order = Journal(store, NAME, WRITER), planned(1, 4, GLD, DRILL)
    add(journal, read())
    add(journal, decision(order))
    for entry in route("Acknowledged", order):
        add(journal, entry)
    code, out, _ = switch(store, "off", DRILL)
    assert code == ithildin.DONE and "since the journal names it" in out
    assert order.client_order_id in out


def held(store: Memory, *fills, source: str) -> None:
    """A journal that brought `fills` into the drill's book, with no live order."""
    journal = Journal(store, NAME, WRITER)
    seen = add(journal, read())
    given = {"strategy": DRILL, "account": NAME, "read": seen, "switch": True}
    bring_in(journal, *fills, source=source, **given)


BOUGHT, SOLD = fill("x::1", "x-1", 1), fill("x::2", "x-2", -1)


@pytest.mark.parametrize(
    ("fills", "source"),
    [((BOUGHT,), "other"), ((BOUGHT, SOLD), "broker")],
    ids=["a position", "a close not ended"],
)
def test_a_strategy_the_journal_holds_with_no_live_order_is_stopped(
    fills, source: str, other: bytes
) -> None:
    store = world(other)
    held(store, *fills, source=source)
    view = Journal(store, NAME).view()
    holds = any(view.book.positions_by_strategy.get(DRILL, {}).values())
    assert not view.live and holds is (source == "other")
    assert (view.closing(DRILL) is not None) is (source == "broker")
    code, out, _ = switch(store, "off", DRILL)
    assert code == ithildin.DONE and "since the journal names it" in out
    # `status` says the same of it, so no line calls its switch one that stops nothing.
    out = reading(store, "status")[1]
    (line,) = [one for one in out if one.startswith(f"{NAME} strategy {DRILL}:")]
    said = "Nothing runs it, though the journal gives it a position, a live order or a close"
    assert line.endswith(said)
    assert account_health(store, SHADOW, NOW)["verdict"]["words"] == "A strategy is switched off"


def test_a_journal_whose_book_halts_leaves_a_name_unconfirmed(drill: bytes) -> None:
    store = world(drill)
    an_unmatched_fill(store)
    code, _, err = switch(store, "off", "s0O")
    assert code == ithildin.UNSURE and "the journal: " in err


@pytest.mark.parametrize(
    ("fault", "place"),
    [
        ("no pin", "the next session"),
        ("bad pin", "the next session"),
        ("bad plan", f"the run of {TODAY}"),
    ],
)
def test_a_place_that_is_missing_or_malformed_stops_what_starts_and_no_stop(
    fault: str, place: str, drill: bytes, other: bytes
) -> None:
    store = world(other)
    if fault == "no pin":
        store.blobs.pop(bundle_pin_key())
        store._keys = sorted(store.blobs)
    elif fault == "bad pin":
        put(store, bundle_pin_key(), b'{"strategies": "images"}')
    else:
        put(store, plan_key("shadow", TODAY), b'{"format": 2}')
    # The image's table and the checkout list this one, so neither may stand in for the pin.
    name = IMAGE if fault != "bad plan" else DRILL
    code, out, err = switch(store, "off", name)
    assert code == ithildin.UNSURE and f"{place}: " in err and "switched off" not in out
    code, _, err = switch(store, "on", name)
    assert code == ithildin.REFUSED and f"what {place} runs is not known" in err
    assert off_switch_key(NAME, name) in store.blobs
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    code, _, err = confirmed(store, name, seq)
    assert code == ithildin.REFUSED and f"what {place} runs is not known" in err
    assert store.blobs == before


def day(back: int) -> str:
    return (NOW - timedelta(days=back)).date().isoformat()


def test_the_newest_run_with_no_stop_since_yesterday_is_under_way(
    drill: bytes, other: bytes
) -> None:
    # Yesterday's run stopped, so today's says what runs.
    store = world(other)
    plan(store, OTHER, bundle=other, run=day(1), stopped=True)
    plan(store, DRILL, bundle=drill)
    assert f"since the run of {TODAY} names it" in switch(store, "off", DRILL)[1]
    # Yesterday's run died with no stop, so its containers may still be trading.
    store = world(other)
    plan(store, DRILL, bundle=drill, run=day(1))
    assert f"since the run of {day(1)} names it" in switch(store, "off", DRILL)[1]
    store = world(other)
    plan(store, DRILL, bundle=drill, run=day(2))
    assert switch(store, "off", DRILL)[0] == ithildin.NOTHING


def test_a_mistyped_switch_a_later_one_replaced_says_nothing_of_a_strategy_off(
    drill: bytes,
) -> None:
    class Replaced(Memory):
        def create(self, key, data, sha256):
            tag = super().create(key, data, sha256)
            if key == off_switch_key(NAME, "s0O"):
                self.blobs[key] = b'{"later":true}'
            return tag

    code, out, _ = switch(Replaced(world(drill).blobs), "off", "s0O")
    assert code == ithildin.NOTHING and "a later switch-off replaced this run's" in out
    assert "stays off" not in out


def test_a_mistyped_switch_that_cannot_be_read_back_asks_for_no_rerun(drill: bytes) -> None:
    class Dark(Memory):
        def head(self, key):
            if key == off_switch_key(NAME, "s0O"):
                raise StoreUnavailable(key, "503 SlowDown")
            return super().head(key)

    code, _, err = switch(Dark(world(drill).blobs), "off", "s0O")
    assert code == ithildin.NOTHING and "read back" in err and "A rerun" not in err


class Quiet(Hub):
    def merge_commit(self, pull_request: int) -> str | None:
        raise Unreachable("GitHub did not answer")


@pytest.mark.parametrize(
    ("name", "code", "said"),
    [
        (DRILL, ithildin.UNREACHABLE, "is off and stays off, but it is not journaled"),
        ("s0O", ithildin.NOTHING, "Also, the switch at"),
    ],
)
def test_a_switch_off_whose_entry_fails_says_what_stands_and_keeps_its_ending(
    name: str, code: int, said: str, drill: bytes
) -> None:
    store = world(drill)
    ended, _, err = switch(store, "off", name, hub=Quiet())
    assert ended == code and said in err and "GitHub did not answer" in err
    assert off_switch_key(NAME, name) in store.blobs and stops(store) == []
    # Another switch-off under a name nothing has would stop nothing either.
    assert ("A rerun" in err) is (code == ithildin.UNREACHABLE)


def test_an_entry_that_fails_keeps_the_ending_of_a_name_none_confirms(drill: bytes) -> None:
    store = world(drill, stored=False)
    code, _, err = switch(store, "off", DRILL, hub=Quiet())
    assert code == ithildin.UNSURE and "Also, the switch at" in err and "A rerun" not in err


@pytest.mark.parametrize("stored", [True, False])
def test_a_switch_deleted_before_it_is_read_back_is_not_said_to_stand(
    stored: bool, drill: bytes
) -> None:
    class Gone(Memory):
        def head(self, key):
            if key == off_switch_key(NAME, "s0O"):
                self.blobs.pop(key)
            return super().head(key)

    code, _, err = switch(Gone(world(drill, stored).blobs), "off", "s0O")
    assert code == (ithildin.NOTHING if stored else ithildin.UNSURE)
    assert "off.json is stored" not in err and "removes it" not in err
    assert ("was deleted before" if stored else "no switch stands") in err


class Moved(Hub):
    """A GitHub whose release lists the image's strategies otherwise than this checkout."""

    def __init__(self, files) -> None:
        super().__init__()
        self.files = files


@pytest.fixture
def moved(tmp_path) -> Moved:
    listed = tmp_path / "src/ithildinruntime/core/accounts.py"
    listed.parent.mkdir(parents=True)
    listed.write_text("# another release's table\n")
    return Moved(tmp_path)


def test_a_checkout_behind_the_release_never_says_a_switch_stops_nothing(moved: Moved) -> None:
    store = world()
    code, _, err = switch(store, "off", "newer", hub=moved)
    assert code == ithildin.UNSURE and PULL in err
    assert "this checkout's core/accounts.py differs from the release's" in err
    assert "stops nothing" not in err and "strategy on" not in err
    before = dict(store.blobs)
    code, _, err = switch(store, "on", "newer", hub=moved)
    assert code == ithildin.REFUSED and "Check out that commit" in err
    assert store.blobs == before
    lines = "\n".join(reading(store, "status")[1])
    assert "This checkout does not list it among the image's strategies" in lines
    assert "stops nothing" not in lines
    (row,) = [s for s in account_health(store, SHADOW, NOW)["strategies"] if s["state"] == "off"]
    assert row["strategy"] == "newer" and not row["idle"] and not row["named"]
    got = account_health(store, SHADOW, NOW)
    assert got["verdict"]["words"] != "A strategy is switched off"
    (need,) = [n["what"] for n in got["needs"] if "newer" in n["what"]]
    assert need.startswith("An off switch stands under newer. This checkout does not list it")


def test_a_checkout_behind_the_release_never_says_the_next_session_drops_a_strategy(
    moved: Moved,
) -> None:
    store = world()
    plan(store, "newer")
    assert switch(store, "off", "newer", hub=moved)[0] == ithildin.DONE
    before = dict(store.blobs)
    code, out, err = switch(store, "on", "newer", hub=moved)
    assert code == ithildin.REFUSED and "Check out that commit" in err
    assert "the next one does not" not in out and store.blobs == before
    lines = "\n".join(reading(store, "status")[1])
    rows = account_health(store, SHADOW, NOW)["strategies"]
    (row,) = [one["runs"] for one in rows if one["strategy"] == "newer"]
    for said in (lines, row):
        assert f"un of {TODAY}, still under way, runs it, and this checkout does not" in said
        assert "the next session does not" not in said


def test_a_stop_by_this_checkouts_list_alone_says_so(drill: bytes) -> None:
    store = world()
    code, out, _ = switch(store, "off", IMAGE)
    assert code == ithildin.DONE
    assert (
        "since this checkout's list of the image's strategies names it, and the release may not"
        in out
    )
    # The running plan names what the release itself runs, so it speaks for the list.
    plan(store, IMAGE)
    code, out, _ = switch(store, "off", IMAGE)
    assert code == ithildin.DONE and f"since the run of {TODAY} names it" in out
    assert "the release may not" not in out
    # A bundle runs today, so the stop holds from the next session and the line says so.
    plan(store, DRILL, bundle=drill)
    code, out, _ = switch(store, "off", IMAGE)
    assert code == ithildin.DONE and "so this stops nothing before the next session" in out


@pytest.mark.parametrize("case", ["the image", "a bundle", "no pin"])
def test_a_stop_that_waits_on_github_has_said_what_it_knows(
    case: str, moved: Moved, drill: bytes
) -> None:
    out, said = io.StringIO(), []

    class Slow(Moved):
        def tree(self, ref, into):
            said.append(out.getvalue())
            return super().tree(ref, into)

        def merge_commit(self, pull_request):
            said.append(out.getvalue())
            return super().merge_commit(pull_request)

    store = world(drill if case == "a bundle" else None)
    if case == "no pin":
        store.blobs.pop(bundle_pin_key())
    tools = Tools(store, lambda: BY, Slow(moved.files), lambda: NOW, writer=WRITER)
    argv = ["strategy", "off", "--account", NAME, "--strategy", "newer", "--reason", "why"]
    code = ithildin.main(argv, tools=lambda _: tools, out=out, err=io.StringIO())
    assert code == (ithildin.NOTHING if case == "a bundle" else ithildin.UNSURE)
    assert "no place read so far names newer" in said[0] and PULL in said[0]


def test_a_fill_is_refused_where_the_release_may_list_a_strategy_the_checkout_does_not(
    moved: Moved,
) -> None:
    store = world()
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    code, _, err = confirmed(store, "newer", seq, hub=moved)
    assert code == ithildin.REFUSED and "Check out that commit" in err and store.blobs == before


def test_a_fill_is_refused_where_only_a_newer_checkout_lists_the_strategy(moved: Moved) -> None:
    """The checkout names it and the release may not, and a fill in the book cannot be undone."""
    store = world()
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    code, _, err = confirmed(store, SHADOW.strategies[0], seq, hub=moved)
    assert code == ithildin.REFUSED and "Check out that commit" in err and store.blobs == before


def test_a_fill_is_refused_where_the_release_gives_the_strategy_other_settings(
    tmp_path: Path,
) -> None:
    settings = f"strategies/{IMAGE}.toml"
    store = world()
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    code, _, err = confirmed(store, IMAGE, seq, hub=Moved(of_the_release(tmp_path, settings)))
    assert code == ithildin.REFUSED and store.blobs == before
    assert f"this checkout's {settings} differs from the release's" in err


def of_the_release(folder: Path, *changed: str) -> Path:
    """A release's files in `folder`, the same as this checkout's except for those `changed`."""
    ours, theirs = Path(running.accounts.__file__).parents[1], folder / "src/ithildinruntime"
    for file in ("core/accounts.py", f"strategies/{IMAGE}.toml"):
        (theirs / file).parent.mkdir(parents=True)
        more = b"# another release's\n" if file in changed else b""
        (theirs / file).write_bytes((ours / file).read_bytes() + more)
    return folder


def test_a_fill_of_the_running_images_strategy_asks_nothing_of_a_list_no_session_reads(
    drill: bytes, tmp_path: Path
) -> None:
    """A bundle comes next, so the image's list decides nothing and its settings do."""
    store = world(drill)
    plan(store, IMAGE)
    hub = Moved(of_the_release(tmp_path, "core/accounts.py"))
    code, out, err = confirmed(store, IMAGE, an_unmatched_fill(store), hub=hub)
    assert (code, err) == (ithildin.DONE, "") and "the next one does not" in out


def test_a_fill_of_the_running_images_strategy_needs_its_settings_with_a_bundle_next(
    drill: bytes, tmp_path: Path
) -> None:
    settings = f"strategies/{IMAGE}.toml"
    store = world(drill)
    plan(store, IMAGE)
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    code, _, err = confirmed(store, IMAGE, seq, hub=Moved(of_the_release(tmp_path, settings)))
    assert code == ithildin.REFUSED and store.blobs == before
    assert f"this checkout's {settings} differs from the release's" in err


def test_a_fill_of_the_running_bundles_strategy_needs_the_list_the_next_session_reads(
    drill: bytes, moved: Moved
) -> None:
    store = world()
    plan(store, DRILL, bundle=drill)
    put(store, bundle_key(sha(drill)), drill)
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    code, out, err = confirmed(store, DRILL, seq, hub=moved)
    assert code == ithildin.REFUSED and "core/accounts.py differs from the release's" in err
    assert "the next one does not" not in out and store.blobs == before


def test_a_pin_unread_on_the_second_look_is_not_called_a_change(drill: bytes) -> None:
    store = world(drill)
    assert switch(store, "off", "s0O")[0] == ithildin.NOTHING

    class Second(Memory):
        looks = 0

        def get(self, key: str) -> bytes:
            self.looks += key == bundle_pin_key()
            if key == bundle_pin_key() and self.looks == 2:
                raise StoreUnavailable(key, "503 SlowDown")
            return super().get(key)

    code, _, err = switch(held := Second(store.blobs), "on", "s0O")
    assert code == ithildin.UNREACHABLE and "503 SlowDown" in err and "has changed" not in err
    assert off_switch_key(NAME, "s0O") in held.blobs


def test_the_list_compared_is_the_pinned_releases() -> None:
    """A checkout level with `main` and ahead of the release has to differ from what is read."""
    hub = Hub()
    assert switch(world(), "off", "newer", hub=hub)[0] == ithildin.NOTHING
    assert [asked for asked in hub.asked if asked.startswith("tree")] == [f"tree {COMMIT[:4]}"]


def test_an_account_on_a_bundle_compares_no_list(moved: Moved, drill: bytes) -> None:
    store = world(drill)
    assert switch(store, "off", "s0O", hub=moved)[0] == ithildin.NOTHING
    assert switch(store, "on", "s0O", hub=moved)[0] == ithildin.DONE
    code, _, err = confirmed(store, DRILL, an_unmatched_fill(store), hub=moved)
    assert (code, err) == (ithildin.DONE, "")


def test_an_archive_without_the_list_leaves_the_name_unconfirmed(tmp_path) -> None:
    store = world()
    code, _, err = switch(store, "off", "newer", hub=Moved(tmp_path))
    assert code == ithildin.UNSURE and "could not be compared" in err
    assert stops(store) == ["newer"]


def test_a_release_no_one_can_read_leaves_the_name_unconfirmed() -> None:
    class Down(Hub):
        def tree(self, ref, into):
            raise Unreachable("GitHub gave no archive")

    store = world()
    code, _, err = switch(store, "off", "newer", hub=Down())
    assert code == ithildin.UNSURE and "GitHub gave no archive" in err
    code, _, err = switch(store, "on", "newer", hub=Down())
    assert code == ithildin.UNREACHABLE and off_switch_key(NAME, "newer") in store.blobs


def test_a_name_the_checkout_lists_asks_github_for_no_files() -> None:
    hub = Hub()
    assert switch(world(), "off", IMAGE, hub=hub)[0] == ithildin.DONE
    assert not [asked for asked in hub.asked if asked.startswith("tree")]


def test_a_switch_off_for_the_next_session_alone_says_so(drill: bytes, other: bytes) -> None:
    store = world(other)
    plan(store, DRILL, bundle=drill)
    code, out, _ = switch(store, "off", OTHER)
    assert code == ithildin.DONE
    assert f"The run of {TODAY}, still under way, does not run it" in out
    assert "still under way" not in switch(store, "off", DRILL)[1]
    plan(store, bundle=drill)
    assert "still under way" not in switch(store, "off", OTHER)[1], "a holiday's plan"
    held = unreadable(store, plan_key("shadow", TODAY))
    code, out, _ = switch(held, "off", OTHER)
    assert code == ithildin.DONE and f"Whether the run of {TODAY} runs it is not known" in out


# strategy on


def test_a_switch_on_refuses_until_the_bundle_can_be_read(drill: bytes) -> None:
    store = world(drill)
    assert switch(store, "off", DRILL)[0] == ithildin.DONE
    held = store.blobs.pop(bundle_key(sha(drill)))
    store._keys = sorted(store.blobs)
    code, _, err = switch(store, "on", DRILL)
    assert code == ithildin.REFUSED and "what the next session runs is not known" in err
    assert off_switch_key(NAME, DRILL) in store.blobs
    code, _, err = switch(unreadable(store, bundle_pin_key()), "on", DRILL)
    assert code == ithildin.UNREACHABLE and "503 SlowDown" in err
    put(store, bundle_key(sha(drill)), held)
    assert switch(store, "on", DRILL)[0] == ithildin.DONE
    assert off_switch_key(NAME, DRILL) not in store.blobs


@pytest.mark.parametrize("fault", ["torn", "unread"])
def test_a_switch_on_of_what_the_next_session_runs_needs_no_running_plan(
    fault: str, drill: bytes
) -> None:
    store = world(drill)
    assert switch(store, "off", DRILL)[0] == ithildin.DONE
    key = plan_key("shadow", TODAY)
    put(store, key, b"{")
    given = store if fault == "torn" else unreadable(store, key)
    code, _, err = switch(given, "on", DRILL)
    assert (code, err) == (ithildin.DONE, "") and off_switch_key(NAME, DRILL) not in given.blobs


def test_a_switch_on_removes_a_switch_under_a_name_nothing_runs(drill: bytes) -> None:
    store = world(drill)
    assert switch(store, "off", "s0O")[0] == ithildin.NOTHING
    code, out, _ = switch(store, "on", "s0O")
    assert code == ithildin.DONE and "only remove its off switch, and starts nothing" in out
    assert off_switch_key(NAME, "s0O") not in store.blobs
    assert isinstance(persons(store)[-1], StrategyOnEntry)
    code, _, err = switch(store, "on", "s0O")
    assert code == ithildin.REFUSED and "no off switch is stored" in err and DRILL in err


def test_a_switch_on_of_a_strategy_the_next_session_drops_says_so(
    drill: bytes, other: bytes
) -> None:
    store = world(other)
    plan(store, DRILL, bundle=drill)
    assert switch(store, "off", DRILL)[0] == ithildin.DONE
    code, out, _ = switch(store, "on", DRILL)
    assert code == ithildin.DONE and f"runs {DRILL}, and the next one does not" in out


@pytest.mark.parametrize("moves", ["pin", "lost bundle", "plan", "release"])
def test_what_moves_to_a_strategy_as_its_switch_is_removed_keeps_the_switch(
    moves: str, drill: bytes, other: bytes, tmp_path: Path
) -> None:
    store = world(None if moves == "release" else other)
    hub = Moved(of_the_release(tmp_path))
    assert switch(store, "off", DRILL, hub=hub)[0] == ithildin.NOTHING

    class Mover(Moved):
        def merge_commit(self, pull_request: int) -> str | None:
            if moves == "plan":
                plan(store, DRILL, bundle=drill)
            elif moves == "release":
                # The release it moves to may list the name, and this run compared the old one.
                put(store, release_pin_key(), json.dumps({"digest": f"sha256:{'9' * 64}"}).encode())
            else:
                pin(store, drill, stored=moves == "pin")
            return super().merge_commit(pull_request)

    code, _, err = switch(store, "on", DRILL, hub=Mover(hub.files))
    said = "no bundle is stored" if moves == "lost bundle" else "has changed since this run began"
    assert code == ithildin.REFUSED and said in err
    assert off_switch_key(NAME, DRILL) in store.blobs
    assert not [one for one in persons(store) if isinstance(one, StrategyOnEntry)]


def test_a_pin_that_moves_before_a_delete_is_finished_keeps_the_switch(
    drill: bytes, other: bytes
) -> None:
    """An earlier run journaled the switch-on and its delete was lost, so only that is left."""
    store = world(other)
    assert switch(store, "off", DRILL)[0] == ithildin.NOTHING
    key = off_switch_key(NAME, DRILL)
    off = store.head(key)
    done = StrategyOnEntry(DRILL, off.etag, off.stored_at, "a typo", BY)
    add(Journal(store, NAME, WRITER), done)

    class Mover(Hub):
        def merge_commit(self, pull_request: int) -> str | None:
            pin(store, drill)
            return super().merge_commit(pull_request)

    code, _, err = switch(store, "on", DRILL, hub=Mover())
    assert code == ithildin.REFUSED and "has changed since this run began" in err
    assert key in store.blobs


# fill confirm


def confirmed(store, name: str, seq: int, **given):
    argv = ("fill", "confirm", "--account", NAME, "--entries", str(seq), "--strategy", name)
    return run(store, *argv, "--source", "other", "--reason", "by hand", **given)


def an_unmatched_fill(store: Memory, instrument=GLD) -> int:
    journal = Journal(store, NAME, WRITER)
    seen = add(journal, read())
    return add(journal, unmatched_fill(fill("x::1", "x-1", 1, "45", instrument), seen))


def test_a_fill_enters_the_book_of_a_bundles_strategy(drill: bytes) -> None:
    store = world(drill)
    seq = an_unmatched_fill(store)
    code, _, err = confirmed(store, DRILL, seq)
    assert (code, err) == (ithildin.DONE, "")
    (made,) = Journal(store, NAME).view().outside_fills.values()
    assert isinstance(made.entry, OutsideFillEntry) and made.entry.strategy == DRILL


def test_a_fill_is_refused_before_any_write_where_the_bundle_cannot_be_read(drill: bytes) -> None:
    store = world(drill, stored=False)
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    code, _, err = confirmed(store, DRILL, seq)
    assert code == ithildin.REFUSED and "what the next session runs is not known" in err
    assert "This run wrote nothing" in err and store.blobs == before


@pytest.mark.parametrize("fault", ["torn", "unread"])
def test_a_fill_is_refused_where_the_running_sessions_plan_cannot_be_read(
    fault: str, drill: bytes
) -> None:
    store = world(drill)
    key = plan_key("shadow", TODAY)
    put(store, key, b"{")
    seq = an_unmatched_fill(store)
    before = dict(store.blobs)
    held = unreadable(store, key) if fault == "unread" else store
    code, _, err = confirmed(held, DRILL, seq)
    assert code == (ithildin.UNREACHABLE if fault == "unread" else ithildin.REFUSED)
    assert f"what the run of {TODAY} runs is not known" in err and store.blobs == before


def test_a_rerun_on_a_confirmed_fill_answers_after_the_pin_has_moved(
    drill: bytes, other: bytes
) -> None:
    store = world(drill)
    seq = an_unmatched_fill(store)
    assert confirmed(store, DRILL, seq)[0] == ithildin.DONE
    pin(store, other, stored=False)
    before = dict(store.blobs)
    code, out, err = confirmed(store, DRILL, seq)
    assert (code, err) == (ithildin.DONE, "") and store.blobs == before
    assert "nothing to do" in out


def test_a_fill_of_a_strategy_the_next_session_drops_says_so_before_it_writes(
    drill: bytes, other: bytes
) -> None:
    store = world(other)
    plan(store, DRILL, bundle=drill)
    put(store, bundle_key(sha(drill)), drill)
    code, out, err = confirmed(store, DRILL, an_unmatched_fill(store))
    lines = out.splitlines()
    assert (code, err) == (ithildin.DONE, "")
    assert f"runs {DRILL}, and the next one does not" in lines[0]


def test_a_fill_in_an_instrument_the_bundles_strategy_does_not_trade_is_refused(
    drill: bytes,
) -> None:
    store = world(drill)
    code, _, err = confirmed(store, DRILL, an_unmatched_fill(store, InstrumentId("SPY")))
    assert code == ithildin.REFUSED and "SPY" in err and "This run wrote nothing" in err
    # What the strategy does trade is a setting of the bundle's, which no line repeats.
    assert "GLD" not in err and "USO" not in err


def test_only_an_instrument_both_sessions_trade_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    # The session under way runs one bundle and the next another, whose file drops USO.
    trades = {"a": ("GLD", "USO"), "b": ("GLD",)}

    class Source:
        def __init__(self, bundle: str) -> None:
            self.bundle = bundle

        def strategies(self, names):
            return (SimpleNamespace(instruments=trades[self.bundle]),)

    monkeypatch.setattr(running, "StrategySource", Source)
    monkeypatch.setattr(running, "_bundle", lambda find, sha256: sha256)
    answers = [running.Answer("one", (DRILL,), "a"), running.Answer("two", (DRILL,), "b")]
    made = Tools(Memory(), str, Hub(), lambda: NOW)
    assert running.instruments_of(made, answers, DRILL) == ("GLD",)
    assert running.instruments_of(made, answers[:1], DRILL) == ("GLD", "USO")


# status and the dashboard


def test_status_and_the_page_list_a_bundles_strategies_and_ask_github_nothing(
    drill: bytes,
) -> None:
    store = world(drill)
    plan(store, DRILL, bundle=drill)
    code, out, err = reading(store, "status")
    assert (code, err) == (ithildin.DONE, "")
    assert f"{NAME} strategy {DRILL}: on, since no off switch is stored" in out
    assert not [line for line in out if line.startswith(f"{NAME} strategy {IMAGE}")]
    got = account_health(store, SHADOW, NOW)
    assert got["strategies"] == [
        {"strategy": DRILL, "state": "on", "runs": None, "named": True, "idle": False}
    ]


def test_where_the_sessions_differ_both_are_shown_and_each_is_named(
    drill: bytes, other: bytes
) -> None:
    store = world(other)
    plan(store, DRILL, bundle=drill)
    lines = "\n".join(reading(store, "status")[1])
    here = f"the run of {TODAY}, still under way, runs it, and the next session does not"
    assert f"strategy {DRILL}: on, since no off switch is stored. T{here[1:]}" in lines
    then = f"the next session runs it, and the run of {TODAY}, still under way, does not run it"
    assert f"strategy {OTHER}: on, since no off switch is stored. T{then[1:]}" in lines
    shown = {s["strategy"]: s["runs"] for s in account_health(store, SHADOW, NOW)["strategies"]}
    assert shown == {DRILL: here, OTHER: then}


def test_a_name_this_checkout_alone_lists_is_not_said_to_run_next(drill: bytes) -> None:
    store = world()
    plan(store, DRILL, bundle=drill)
    lines = "\n".join(reading(store, "status")[1])
    rows = account_health(store, SHADOW, NOW)["strategies"]
    (row,) = [one["runs"] for one in rows if one["strategy"] == IMAGE]
    for said in (lines, row):
        assert (
            "his checkout lists it among the image's strategies, though the release may not" in said
        )
        assert "he next session runs it" not in said


def test_status_and_the_page_list_a_switch_no_strategy_has(drill: bytes) -> None:
    store = world(drill)
    assert switch(store, "off", "s0O")[0] == ithildin.NOTHING
    code, out, _ = reading(store, "status")
    (line,) = [line for line in out if line.startswith(f"{NAME} strategy s0O")]
    assert code == ithildin.DONE and "switched off" in line
    assert "Nothing runs it, so its off switch stops nothing" in line
    got = account_health(store, SHADOW, NOW)
    (row,) = [s for s in got["strategies"] if s["strategy"] == "s0O"]
    assert row["idle"] and row["state"] == "off"
    assert got["verdict"]["words"] != "A strategy is switched off"
    (need,) = [n["what"] for n in got["needs"] if "stands under s0O" in n["what"]]
    assert "`ithildin status` gives the command that removes it" in need
    assert f"`ithildin strategy on --account {NAME} --strategy s0O --reason <why>`" in line


def test_a_switch_stored_under_no_strategys_name_hides_nothing_else(drill: bytes) -> None:
    store = world(drill)
    put(store, f"accounts/{NAME}/strategies/Bad Name/off.json", b"{}")
    put(store, f"accounts/{NAME}/strategies//off.json", b"{}")
    put(store, f"accounts/{NAME}/strategies/", b"")
    code, out, _ = reading(store, "status")
    lines = "\n".join(out)
    assert code == ithildin.REFUSED and "Bad Name" not in lines
    assert "one is stored under a name no strategy can have" in lines
    assert f"strategy {DRILL}: on" in lines and "kill switch" in lines
    assert [s["strategy"] for s in account_health(store, SHADOW, NOW)["strategies"]] == [DRILL]


def test_a_plan_that_names_no_strategys_name_hides_nothing_else(drill: bytes) -> None:
    store = world(drill)
    plan(store, "Bad Name", bundle=drill)
    lines = "\n".join(reading(store, "status")[1])
    assert f"what the run of {TODAY} runs is not known" in lines
    assert f"the plan of {TODAY} names a strategy no key can hold" in lines
    assert f"strategy {DRILL}: on" in lines
    got = account_health(store, SHADOW, NOW)
    assert [s["strategy"] for s in got["strategies"]] == [DRILL]
    assert any(f"what the run of {TODAY} runs is not known" in one for one in got["unread"])


@pytest.mark.parametrize("body", [None, b"{"])
def test_a_pin_that_names_no_choice_keeps_the_page_from_reading_as_well(body: bytes | None) -> None:
    store = world()
    store.blobs.pop(bundle_pin_key())
    if body is not None:
        put(store, bundle_pin_key(), body)
    got = account_health(store, SHADOW, NOW)
    assert got["verdict"] == {"state": "warn", "words": "Some reads failed"}


def test_a_holidays_plan_says_nothing_of_which_session_runs_a_strategy(drill: bytes) -> None:
    store = world(drill)
    plan(store, bundle=drill)
    out = reading(store, "status")[1]
    (line,) = [one for one in out if one.startswith(f"{NAME} strategy {DRILL}:")]
    assert line == f"{NAME} strategy {DRILL}: on, since no off switch is stored"


def test_a_journal_that_cannot_be_read_leaves_a_stray_switch_undecided(drill: bytes) -> None:
    store = world(drill)
    assert switch(store, "off", "s0O")[0] == ithildin.NOTHING
    held = unreadable(store, lists=(f"journal/{NAME}/",))
    lines = "\n".join(run_on(held, "status")[1])
    assert "whether the journal gives it a position is not known" in lines
    assert "stops nothing" not in lines


@pytest.mark.parametrize("fault", ["missing", "changed", "unread"])
def test_with_no_bundle_readable_status_and_the_page_still_show_the_rest(
    fault: str, drill: bytes
) -> None:
    store = world(drill, stored=False)
    key = bundle_key(sha(drill))
    if fault != "missing":
        put(store, key, drill if fault == "unread" else drill + b" ")
    put(store, off_switch_key(NAME, DRILL), b"{}")
    put(store, kill_switch_key(NAME), b"")
    held = Failing(store.blobs, "503 SlowDown", gets={key} if fault == "unread" else ())
    code, out, _ = run_on(held, "status")
    lines = "\n".join(out)
    assert code == (ithildin.UNREACHABLE if fault == "unread" else ithildin.REFUSED)
    assert f"strategy {DRILL}: switched off" in lines and "kill switch: pulled" in lines
    assert "Whether the next session runs it is not known" in lines
    assert "stops nothing" not in lines
    got = account_health(held, SHADOW, NOW)
    (row,) = got["strategies"]
    assert (row["strategy"], row["state"], row["idle"]) == (DRILL, "off", False)
    assert got["unread"] and got["switch"]["state"] == "pulled"


def test_a_fault_met_twice_is_said_once(drill: bytes) -> None:
    store = world(drill)
    plan(store, DRILL, bundle=drill)
    held = Failing(store.blobs, "503 SlowDown", gets={bundle_pin_key(), plan_key("shadow", TODAY)})
    out = run_on(held, "status")[1]
    said = [line for line in out if line.startswith(NAME) and "503 SlowDown" in line]
    assert len(said) == 2
    for place in ("the next session", f"the run of {TODAY}"):
        said = f"{NAME} strategies: what {place} runs is not known"
        (line,) = [one for one in out if one.startswith(said)]
        assert "one with no off switch stored may be missing here" in line


def test_a_run_older_than_yesterday_is_not_under_way(drill: bytes, other: bytes) -> None:
    store = world(other)
    old = (NOW - timedelta(days=3)).date().isoformat()
    plan(store, DRILL, bundle=drill, run=old)
    assert switch(store, "off", DRILL)[0] == ithildin.NOTHING
