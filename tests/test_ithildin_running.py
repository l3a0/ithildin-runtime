"""What an account runs, as `ithildin`'s commands read it where a strategy bundle may run.

Each bundle here is `tests/support/bundles.py`'s example of a public strategy under a listed
id, `s00` for the drill and `s01` for `chan_bollinger`, so nothing here is a private one's.
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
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
    bundle_key,
    bundle_pin_key,
    encode,
    kill_switch_key,
    off_switch_key,
    plan_key,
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
    GLD,
    Memory,
    add,
    decision,
    fill,
    planned,
    read,
    route,
    unmatched_fill,
)
from tests.test_ithildin import DIGEST, NAME, NOW, WRITER, Hub, put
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
    assert "whether it stops anything is not known" in err and PULL in err
    assert f"no bundle is stored at {bundle_key(sha(drill))}" in err
    assert "no strategy was stopped" not in err and "switched off" not in out + err
    assert off_switch_key(NAME, DRILL) in store.blobs and stops(store) == [DRILL]


@pytest.mark.parametrize("missing", ["pin", "bundle", "runs", "plan"])
def test_each_place_that_cannot_be_read_leaves_a_name_unconfirmed(
    missing: str, drill: bytes, other: bytes
) -> None:
    store = world(drill)
    plan(store, DRILL, bundle=drill)
    fails = {
        "pin": (bundle_pin_key(),),
        "bundle": (bundle_key(sha(drill)),),
        "plan": (plan_key("shadow", TODAY),),
        "runs": (),
    }[missing]
    lists = ("runs/shadow/",) if missing == "runs" else ()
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


def test_a_switch_on_removes_a_switch_under_a_name_nothing_runs(drill: bytes) -> None:
    store = world(drill)
    assert switch(store, "off", "s0O")[0] == ithildin.NOTHING
    code, out, _ = switch(store, "on", "s0O")
    assert code == ithildin.DONE and "removes its off switch and starts nothing" in out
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


# fill confirm


def confirmed(store, name: str, seq: int, **given):
    argv = ("fill", "confirm", "--account", NAME, "--entries", str(seq), "--strategy", name)
    return run(store, *argv, "--source", "other", "--reason", "by hand", **given)


def an_unmatched_fill(store: Memory, instrument=GLD) -> int:
    journal = Journal(store, NAME, WRITER)
    add(journal, read())
    add(journal, decision())
    return add(journal, unmatched_fill(fill("x::1", "x-1", 1, "45", instrument)))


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
    assert store.blobs == before


def test_a_fill_in_an_instrument_the_bundles_strategy_does_not_trade_is_refused(
    drill: bytes,
) -> None:
    store = world(drill)
    code, _, err = confirmed(store, DRILL, an_unmatched_fill(store, InstrumentId("SPY")))
    assert code == ithildin.REFUSED and "SPY" in err and "This run wrote nothing" in err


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
    assert got["strategies"] == [{"strategy": DRILL, "state": "on", "runs": None, "idle": False}]


def test_where_the_sessions_differ_both_are_shown_and_each_is_named(
    drill: bytes, other: bytes
) -> None:
    store = world(other)
    plan(store, DRILL, bundle=drill)
    lines = "\n".join(reading(store, "status")[1])
    here = f"the run of {TODAY}, still under way, runs it, and the next session does not"
    assert f"strategy {DRILL}: on, since no off switch is stored. T{here[1:]}" in lines
    then = f"the next session runs it, and the run of {TODAY}, still under way, does not"
    assert f"strategy {OTHER}: on, since no off switch is stored. T{then[1:]}" in lines
    shown = {s["strategy"]: s["runs"] for s in account_health(store, SHADOW, NOW)["strategies"]}
    assert shown == {DRILL: here, OTHER: then}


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
    assert any("stands under s0O" in n["what"] for n in got["needs"])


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


def test_a_run_older_than_yesterday_is_not_under_way(drill: bytes, other: bytes) -> None:
    store = world(other)
    old = (NOW - timedelta(days=3)).date().isoformat()
    plan(store, DRILL, bundle=drill, run=old)
    assert switch(store, "off", DRILL)[0] == ithildin.NOTHING
