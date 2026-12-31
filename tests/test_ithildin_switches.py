"""`ithildin switch pull|clear` and `ithildin strategy off|on`, against a store in memory.

The two stops write their blob before the release check, so a check that
refuses leaves the stop standing and unjournaled. The two releases check first
and write nothing it refuses. Each delete carries the tag the run read, so a
write that lands after the read survives it.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from ithildinruntime.core import (
    UNNAMED,
    BlobMissing,
    Conflict,
    Halt,
    Mode,
    StaleTag,
    StoredBlob,
    StoreUnavailable,
    SwitchEntry,
    SwitchPull,
    body_bytes,
    kill_switch_key,
    off_switch_key,
    read_body,
    sha256_of,
    strategy_halt_key,
)
from ithildinruntime.core.accounts import Account
from ithildinruntime.core.broker_step import NO_SITE
from ithildinruntime.journal import (
    REASON_LIMIT,
    AbandonedEntry,
    IntentEntry,
    Journal,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchClearNamedEntry,
    SwitchDoneEntry,
    SwitchPullNamedEntry,
)
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import switches
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.release_check import Unreachable
from ithildinruntime.runtime.ithildin.switches import STOP_REASON
from tests.support.journals import (
    AT,
    BY,
    Memory,
    add,
    bring_in,
    close,
    decision,
    fill,
    opening,
    planned,
    read,
    unmatched_fill,
)
from tests.support.queues import Alarms, storage
from tests.test_ithildin import (
    COMMIT,
    HALT,
    NAME,
    NOW,
    PROMOTED,
    WHO,
    WRITER,
    Hub,
    caps,
    fired,
    promoted,
    put,
    released,
)

SWITCH = kill_switch_key(NAME)
CHAN = "drill_rest"
OFF = off_switch_key(NAME, CHAN)
PAPER = Account("paper1", "paper", Mode.PAPER, "paper", "us-east-1", "b", (CHAN,))
# The two stops: the command, the blob it writes, and what its line says stands.
STOPS = {
    "pull": (("switch", "pull", "--account", NAME), SWITCH, "stays pulled"),
    "off": (("strategy", "off", "--account", NAME, "--strategy", CHAN), OFF, "stays off"),
}


# The modes whose runs build no broker, as the release holds them, before any test sets its own.
REAL_NO_BROKER = switches._NO_BROKER


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    """Shadow1 as if its runs built no broker, so a stop there owes no wait for execution.

    Most tests here are of the stops' writes and their lines, which every mode shares,
    so they run on shadow1 where no wait is owed. The tests of the wait set their own,
    and tests/test_ithildin_switches.py's test of the real set reads `REAL_NO_BROKER`.
    """
    monkeypatch.setattr(switches, "_NO_BROKER", frozenset({Mode.SHADOW, Mode.PAPER}))


def ready(name: str = NAME) -> Memory:
    """A store whose releases read every kind, and whose journal holds its opening."""
    store = Memory()
    released(store)
    put(store, f"accounts/{name}/caps.json", caps())
    journal = Journal(store, name, WRITER)
    journal.record(journal.view(), opening(account=name), NOW)
    return store


def run(store, *argv: str, hub: Hub | None = None, caller=lambda: BY):
    """Run one command on shadow1, where `no_wait` owes no wait."""
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, caller, hub or Hub(), lambda: NOW, writer=WRITER, sleep=_no_sleep)
    code = ithildin.main(list(argv), tools=lambda _: made, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _no_sleep(seconds: float) -> None:
    raise AssertionError(f"slept {seconds} seconds where no wait was owed")


def persons(store, name: str = NAME) -> list:
    return list(Journal(store, name).view().persons.values())


def never_in_force(kind: str, account: str, said: str) -> None:
    """A stop whose write the run could not confirm: no line says, in the tool's words, it stands.

    The words come from `switches.in_force`, which every line of the pull and the switch-off
    that says a stop is in force, landed, standing or staying, builds its words from, so a
    rename of them cannot leave this checking nothing.
    """
    # A line may open a sentence with them, so case does not count.
    for words in switches.in_force(account, None if kind == "pull" else CHAN):
        assert words.lower() not in said.lower(), words


# switch pull


def body(store, name: str = NAME) -> dict:
    """The switch's entries, as the tool reads them."""
    return dict(read_body(store.blobs[kill_switch_key(name)], name))


def nonces(store, entry: str) -> list[str]:
    return [p.nonce for p in body(store)[entry].pulls]


def test_a_pull_writes_the_switch_journals_it_with_the_default_reason_and_says_no_broker() -> None:
    store = ready()
    code, out, err = run(store, "switch", "pull", "--account", NAME, "--name", "drill-a")
    assert (code, err) == (ithildin.DONE, "")
    stored = store.head(SWITCH)
    (nonce,) = nonces(store, "drill-a")
    assert persons(store) == [
        SwitchPullNamedEntry(stored.etag, stored.stored_at, "drill-a", nonce, True, STOP_REASON, BY)
    ]
    assert [p.reason for p in body(store)["drill-a"].pulls] == [STOP_REASON]
    assert body(store)["drill-a"].pulls[0].at == NOW
    assert f"entry 2 journals the pull, by {WHO}" in out
    assert "shadow builds no broker yet, so no order rests there" in out
    assert "beside the entries" not in out
    assert "the version holding this pull was stored 2026-10-01T19:40:00Z" in out


class Seconds(Memory):
    """A store that gives each version it writes a second of its own, as S3's stored times do."""

    def __init__(self, blobs) -> None:
        super().__init__(blobs)
        self.at: dict[str, datetime] = {}

    def _stamp(self, tag: str) -> str:
        self.at[tag] = AT + timedelta(seconds=len(self.at) + 1)
        return tag

    def create(self, key, data, sha256):
        tag = super().create(key, data, sha256)
        return self._stamp(tag) if key == SWITCH else tag

    def replace_if_match(self, key, data, sha256, etag):
        tag = super().replace_if_match(key, data, sha256, etag)
        return self._stamp(tag) if key == SWITCH else tag

    def head(self, key):
        stored = super().head(key)
        return replace(stored, stored_at=self.at.get(stored.etag, stored.stored_at))


def test_a_pull_names_its_entry_the_entries_beside_it_and_its_stored_time() -> None:
    store = Seconds(ready().blobs)
    _, first, _ = run(store, "switch", "pull", "--account", NAME, "--name", "b", "--reason", "b")
    assert "the version holding this pull was stored 2026-10-01T19:40:01Z" in first
    _, out, _ = run(store, "switch", "pull", "--account", NAME, "--name", "a", "--reason", "a")
    assert "holds a new version with the entry a, beside the entries b" in out
    assert "the version holding this pull was stored 2026-10-01T19:40:02Z" in out
    assert sorted(body(store)) == ["a", "b"]
    created = [p.created for p in persons(store)]
    assert created == [True, False]


def test_a_second_pull_under_a_name_keeps_both_reasons_and_journals_a_pull_of_its_own() -> None:
    store = ready()
    run(store, "switch", "pull", "--account", NAME, "--name", "a", "--reason", "first")
    first = store.head(SWITCH).etag
    code, out, _ = run(store, "switch", "pull", "--account", NAME, "--name", "a", "--reason", "2")
    assert code == ithildin.DONE and "beside the entries a" in out
    assert [p.reason for p in body(store)["a"].pulls] == ["first", "2"]
    pulls = persons(store)
    assert [p.reason for p in pulls] == ["first", "2"]
    assert pulls[0].switch == first != pulls[1].switch == store.head(SWITCH).etag
    assert [p.nonce for p in pulls] == nonces(store, "a")
    newest = nonces(store, "a")[-1]
    assert clear(store, "a")[0] == ithildin.DONE
    assert persons(store)[-1].nonce == newest


def test_a_pull_the_release_check_refuses_stands_unjournaled_and_a_rerun_pulls_again() -> None:
    store = ready()
    argv = ("switch", "pull", "--account", NAME, "--name", "a")
    code, out, err = run(store, *argv, hub=Hub(holds={COMMIT: False}))
    assert code == ithildin.REFUSED and SWITCH in store.blobs and persons(store) == []
    assert "the kill switch of shadow1 is pulled" in out
    assert "the kill switch is pulled and stays pulled, but it is not journaled" in err
    assert "does not read switch_pull_named" in err
    assert "this version stays unjournaled" in err
    _, shown, _ = run(store, "status", "--account", NAME)
    assert f"{NAME} kill switch entry a: {STOP_REASON} (not journaled, the tool's time " in shown
    first = store.head(SWITCH).etag
    code, _, _ = run(store, *argv)
    assert code == ithildin.DONE and [p.switch for p in persons(store)] == [store.head(SWITCH).etag]
    assert store.head(SWITCH).etag != first
    # The refused journal entry leaves the body with both pulls, the first unjournaled.
    assert len(nonces(store, "a")) == 2 and persons(store)[0].nonce == nonces(store, "a")[1]


class Silent(Hub):
    def merge_commit(self, pull_request: int) -> str | None:
        raise Unreachable("GitHub did not answer")


def test_a_pull_while_github_does_not_answer_still_pulls_the_switch() -> None:
    store = ready()
    code, _, err = run(store, "switch", "pull", "--account", NAME, hub=Silent())
    assert code == ithildin.UNREACHABLE and SWITCH in store.blobs and persons(store) == []
    assert "stays pulled, but it is not journaled: GitHub did not answer" in err


def test_a_stop_lands_while_sts_does_not_answer() -> None:
    def sts() -> str:
        raise RuntimeError("STS did not answer")

    for argv, key in (
        (("switch", "pull", "--account", NAME), SWITCH),
        (("strategy", "off", "--account", NAME, "--strategy", CHAN), OFF),
    ):
        store = ready()
        code, _, err = run(store, *argv, caller=sts)
        assert code == ithildin.UNREACHABLE and key in store.blobs and persons(store) == []
        assert "stays pulled, but it is not journaled: STS" in err or (
            "stays off, but it is not journaled: STS" in err
        )


def test_a_stops_reason_never_keeps_its_blob_from_landing() -> None:
    long = "x" * (REASON_LIMIT + 1)
    for argv, key, stands in (
        (("switch", "pull", "--account", NAME, "--name", "a"), SWITCH, "stays pulled"),
        (("strategy", "off", "--account", NAME, "--strategy", CHAN), OFF, "stays off"),
    ):
        store = ready()
        code, _, err = run(store, *argv, "--reason", long)
        assert code == ithildin.REFUSED and persons(store) == []
        kept = (
            body(store)["a"].pulls[0].reason
            if key == SWITCH
            else json.loads(store.blobs[key])["reason"]
        )
        assert len(kept) == REASON_LIMIT
        assert f"{stands}, but it is not journaled" in err and "more than 1000" in err
        store = ready()
        assert run(store, *argv, "--reason", "  ")[0] == ithildin.DONE
        assert [p.reason for p in persons(store)] == [STOP_REASON]
    code, _, err = run(
        ready(), "switch", "clear", "--account", NAME, "--name", "a", "--reason", " "
    )
    assert code == ithildin.USAGE and "--reason gives no reason" in err


def another(store: Memory, name: str = "other", nonce: str = "ab" * 16) -> None:
    """Add a pull under `name` to the switch, as another cause's pull would, on a new version."""
    entries = dict(body(store))
    held = entries.get(name)
    pull = SwitchPull(f"{name}'s cause", NOW, nonce)
    entries[name] = SwitchEntry((*(held.pulls if held else ()), pull))
    store.blobs[SWITCH] = body_bytes(NAME, entries)


class Rewritten(Memory):
    """A store where another write lands right after this run's create of the switch."""

    then = staticmethod(another)

    def create(self, key, data, sha256):
        tag = super().create(key, data, sha256)
        if key == SWITCH:
            self.then(self)
        return tag


def test_a_pull_journals_the_version_another_cause_rewrote_first_and_not_as_created() -> None:
    """Against the old rule, where a pull replaced before its read journaled nothing."""
    store = Rewritten(ready().blobs)
    code, out, _ = run(store, "switch", "pull", "--account", NAME, "--name", "a")
    assert code == ithildin.DONE
    stored = store.head(SWITCH)
    (pull,) = persons(store)
    assert (pull.switch, pull.pulled_at, pull.name, pull.created) == (
        stored.etag,
        stored.stored_at,
        "a",
        False,
    )
    assert sorted(body(store)) == ["a", "other"]


def test_two_pulls_under_one_name_read_back_on_one_version_each_journal_their_own() -> None:
    """Another pull under `a` lands and journals on the version this run then reads back."""

    def then(s: Memory) -> None:
        another(s, "a", nonce="cd" * 16)
        stored = s.head(SWITCH)
        named(
            s, SwitchPullNamedEntry(stored.etag, stored.stored_at, "a", "cd" * 16, False, "b", BY)
        )

    store = Rewritten(ready().blobs)
    store.then = then
    code, _, _ = run(store, "switch", "pull", "--account", NAME, "--name", "a")
    assert code == ithildin.DONE
    assert sorted(p.nonce for p in persons(store)) == sorted(nonces(store, "a"))
    assert len({(p.switch, p.name) for p in persons(store)}) == 1


@pytest.mark.parametrize("left", ["other", "a"])
def test_a_pull_whose_entry_a_clear_took_before_its_read_back_journals_nothing(left) -> None:
    """A clear took this run's pull first, and the version read back holds `left` alone.

    Under `a`, a pull under the same name landed after that clear, with another random value.
    """
    store = Rewritten(ready().blobs)
    store.then = lambda s: s.blobs.__setitem__(
        SWITCH, body_bytes(NAME, {left: SwitchEntry((SwitchPull("x", NOW, "cd"),))})
    )
    code, _, err = run(store, "switch", "pull", "--account", NAME, "--name", "a")
    assert code == ithildin.REFUSED and persons(store) == []
    assert "no longer holds this run's pull under a" in err
    assert "Pull again if this cause still stands" in err


def test_a_pull_over_a_body_from_before_named_entries_keeps_it_as_unnamed() -> None:
    store = ready()
    put(store, SWITCH, b'{"account":"shadow1","nonce":"0f","reason":"old"}')
    code, out, _ = run(store, "switch", "pull", "--account", NAME, "--name", "a")
    assert code == ithildin.DONE and "beside the entries unnamed" in out
    assert sorted(body(store)) == ["a", UNNAMED]
    assert body(store)[UNNAMED].pulls == (SwitchPull("old", None, "0f"),)
    _, shown, _ = run(store, "status", "--account", NAME)
    assert (
        f"{NAME} kill switch entry unnamed: old (from before named entries, not journaled by "
        "name)" in shown
    )


ONE = SwitchEntry((SwitchPull("r", None, "ab"),))


@pytest.mark.parametrize(
    "unreadable",
    [
        b'{"account":"shadow1","entries":{},"format":1}',
        b'{"format":2}',
        body_bytes(NAME, {"a": ONE}).replace(b'"format":1', b'"format":2'),
        body_bytes("paper1", {"a": ONE}),
        body_bytes(NAME, {f"e{n}": ONE for n in range(33)}),
        body_bytes(NAME, {"a": SwitchEntry(ONE.pulls * 9)}),
        b'{"entries":[]}',
        b'{"account":"shadow1","entries":{"Bad":{"pulls":[{"at":null,"nonce":"","reason":""}]}},'
        b'"format":1}',
        body_bytes(NAME, {"a": SwitchEntry((SwitchPull("r", None, ""),))}),
        # Each pull's random value is checked, not only the first's or the newest's.
        body_bytes(
            NAME, {"a": SwitchEntry((SwitchPull("r", None, ""), SwitchPull("s", None, "cd")))}
        ),
        body_bytes(
            NAME, {"a": SwitchEntry((SwitchPull("r", None, "cd"), SwitchPull("s", None, "")))}
        ),
    ],
)
def test_a_body_whose_entries_cannot_be_read_stays_and_no_clear_by_name_deletes_it(
    unreadable: bytes,
) -> None:
    store = ready()
    put(store, SWITCH, unreadable)
    code, _, err = run(store, "switch", "pull", "--account", NAME, "--name", "a")
    assert code == ithildin.REFUSED and store.blobs[SWITCH] == unreadable and persons(store) == []
    assert "its entries cannot be read" in err and "A rerun changes nothing" in err
    assert switches.NO_CLEAR in err
    for name in (UNNAMED, "a"):
        code, _, err = run(
            store, "switch", "clear", "--account", NAME, "--name", name, "--reason", "r"
        )
        assert code == ithildin.REFUSED and store.blobs[SWITCH] == unreadable
        assert persons(store) == [] and switches.NO_CLEAR in err
    _, shown, _ = run(store, "status", "--account", NAME)
    assert f"{NAME} kill switch: pulled, entries cannot be read" in shown
    assert switches.NO_CLEAR in shown


def test_the_line_with_no_clear_sends_the_person_to_the_owner_and_names_no_command() -> None:
    assert switches.NO_CLEAR == (
        "Tell the owner, who reads why. No command clears the switch from here yet, which #554 "
        "carries"
    )


@pytest.mark.parametrize(
    ("given", "taken"),
    [
        ("a" * 64, "a" * 64),
        ("0-drill", "0-drill"),
        ("a" * 65, None),
        ("", None),
        ("Drill", None),
        (UNNAMED, None),
        ("a drill", None),
    ],
)
def test_a_pull_takes_its_name_or_one_of_its_own(given: str, taken: str | None) -> None:
    store = ready()
    code, out, err = run(store, "switch", "pull", "--account", NAME, "--name", given)
    assert (code, err) == (ithildin.DONE, "")
    (name,) = body(store)
    assert persons(store)[0].name == name
    if taken is not None:
        assert name == taken and "takes the name" not in out
    else:
        assert name.startswith("pull-") and f"this pull takes the name {name}" in out
    assert [p.reason for p in persons(store)] == [STOP_REASON]


def test_two_pulls_with_no_name_print_names_of_their_own() -> None:
    store = ready()
    outs = [run(store, "switch", "pull", "--account", NAME)[1] for _ in range(2)]
    assert len(body(store)) == 2 and len({p.name for p in persons(store)}) == 2
    for out, pull in zip(outs, persons(store), strict=True):
        assert f"this pull takes the name {pull.name}, since none was given" in out


def test_a_pull_past_either_cap_writes_nothing_and_says_the_switch_stands(monkeypatch) -> None:
    monkeypatch.setattr(switches, "SWITCH_ENTRIES", 2)
    monkeypatch.setattr(switches, "SWITCH_PULLS", 2)
    store = ready()
    for name in ("a", "a", "b"):
        assert run(store, "switch", "pull", "--account", NAME, "--name", name)[0] == ithildin.DONE
    before = store.blobs[SWITCH]
    for name, said in (("c", "holds 2 entries"), ("a", "its entry a holds 2 pulls")):
        code, _, err = run(store, "switch", "pull", "--account", NAME, "--name", name)
        assert code == ithildin.REFUSED and store.blobs[SWITCH] == before and said in err
        assert "so the kill switch is pulled, but" in err and len(persons(store)) == 3
        assert "clear an entry whose cause has ended, or pull under " in err


def test_the_caps_are_32_entries_and_8_pulls_an_entry() -> None:
    assert (switches.SWITCH_ENTRIES, switches.SWITCH_PULLS) == (32, 8)


@pytest.fixture
def broker(monkeypatch):
    """Paper as if its runs built a broker, so a pull there waits for `switch_done`."""
    monkeypatch.setattr(switches, "_NO_BROKER", frozenset())


def served_by_execution(store: Memory, slept: list[float]):
    def sleep(seconds: float) -> None:
        slept.append(seconds)
        journal = Journal(store, PAPER.name, WRITER)
        add(journal, read())
        pull = store.head(kill_switch_key(PAPER.name))
        add(journal, SwitchDoneEntry(pull.etag, pull.stored_at, journal.head().seq))

    return sleep


@pytest.mark.parametrize(("offset", "served"), [(1, True), (0, False), (-1, False)])
def test_a_pulls_wait_counts_a_later_versions_switch_done_and_no_other(
    broker, offset: int, served: bool
) -> None:
    """Another cause's pull or clear rewrites the switch, and execution serves that version."""
    store = ready(PAPER.name)

    def sleep(seconds: float) -> None:
        journal = Journal(store, PAPER.name, WRITER)
        add(journal, read())
        pull = store.head(kill_switch_key(PAPER.name))
        at = pull.stored_at + timedelta(seconds=offset)
        add(journal, SwitchDoneEntry('"another"', at, journal.head().seq))

    code, out = run_on(store, sleep, now=AT)
    assert code == (ithildin.DONE if served else ithildin.UNSERVED)
    assert ("says execution's cancels for this pull are done" in out) is served


def test_a_pull_on_an_account_with_a_broker_reads_the_journal_once_at_the_deadline(
    broker,
) -> None:
    store = ready(PAPER.name)
    slept: list[float] = []
    code, out = run_on(store, served_by_execution(store, slept), now=AT)
    # The pull's stored time is AT, 19:40 UTC, so its deadline is two minutes on, before the
    # cutoff at 19:50.
    assert code == ithildin.DONE and slept == [120.0]
    assert "entry 4 says execution's cancels for this pull are done" in out


def run_on(store, sleep, now, hub: Hub | None = None):
    out, err = io.StringIO(), io.StringIO()
    tools = Tools(store, lambda: BY, hub or Hub(), lambda: now, writer=WRITER, sleep=sleep)
    code = _main_on(PAPER, ["switch", "pull", "--account", PAPER.name], tools, out, err)
    return code, out.getvalue() + err.getvalue()


def _main_on(place, argv, made, out, err):
    real = ithildin.account
    ithildin.account = lambda _: place
    try:
        return ithildin.main(argv, tools=lambda _: made, out=out, err=err)
    finally:
        ithildin.account = real


def test_a_pull_no_entry_serves_by_the_deadline_names_the_console_with_its_own_code(
    broker,
) -> None:
    store = ready(PAPER.name)
    slept: list[float] = []
    code, out = run_on(store, slept.append, now=AT + timedelta(seconds=30))
    assert code == ithildin.UNSERVED and slept == [90.0]
    assert "no entry says this pull's cancels are done" in out
    assert "cancel each order still open at the broker's own console" in out
    assert NO_SITE[1:] not in out


# Three bodies a pull refuses over, each leaving the switch as it stood: one that cannot be
# read, one at the entries cap, and one whose entry `a` is at the pulls cap. The caps are
# lowered to 1, so a body of one entry holding one pull meets either.
STANDS = {
    "unreadable": (b'{"format":2}', "A rerun changes nothing"),
    "entries": ({"b": SwitchEntry((SwitchPull("r", None, "ab"),))}, "holds 1 entries"),
    "pulls": ({"a": SwitchEntry((SwitchPull("r", None, "ab"),))}, "its entry a holds 1 pulls"),
}


@pytest.mark.parametrize("cause", sorted(STANDS))
@pytest.mark.parametrize("place", ["paper", "shadow"])
def test_a_pull_refused_over_a_switch_that_stands_names_the_console_and_no_write_by_hand(
    broker, monkeypatch, cause: str, place: str
) -> None:
    """A write by hand would replace every entry that stands, so no refusal here asks for one."""
    monkeypatch.setattr(switches, "SWITCH_ENTRIES", 1)
    monkeypatch.setattr(switches, "SWITCH_PULLS", 1)
    account = PAPER if place == "paper" else ithildin.account(NAME)
    store = ready(account.name)
    key = kill_switch_key(account.name)
    held, says = STANDS[cause]
    put(store, key, held if isinstance(held, bytes) else body_bytes(account.name, held))
    before = store.blobs[key]
    out, err = io.StringIO(), io.StringIO()
    tools = Tools(store, lambda: BY, Hub(), lambda: AT, writer=WRITER, sleep=_no_sleep)
    argv = ["switch", "pull", "--account", account.name, "--name", "a"]
    code = _main_on(account, argv, tools, out, err)
    said = out.getvalue() + err.getvalue()
    assert code == ithildin.REFUSED and store.blobs[key] == before and says in said
    # The phrase is the tool's own, so a rename of the step fails here rather than emptying this.
    assert "blob by hand" in switches._BY_HAND and "blob by hand" not in said
    if place == "paper":
        assert "Meanwhile, cancel each order still open at the broker's own console" in said
    else:
        assert "Meanwhile" not in said and "console" not in said


def test_a_pull_past_its_two_minutes_and_before_the_cutoff_reads_at_once(broker) -> None:
    store = ready(PAPER.name)
    code, out = run_on(store, _no_sleep, now=AT + timedelta(minutes=3))
    assert code == ithildin.UNSERVED and "no entry says this pull's cancels are done" in out


def test_a_pull_stored_past_the_cutoff_names_the_console_at_once(broker) -> None:
    store = Stamped(ready(PAPER.name).blobs)
    store.at = AT + timedelta(minutes=10)
    code, out = run_on(store, _no_sleep, now=store.at)
    assert code == ithildin.UNSERVED
    assert "past its session's cancel cutoff, 2026-10-01T19:50:00+00:00, so cancel" in out


def test_a_pull_served_before_a_slow_run_reaches_its_read_is_confirmed(broker) -> None:
    store = ready(PAPER.name)
    slept: list[float] = []
    serve = served_by_execution(store, slept)

    class Slow(Hub):
        def merge_commit(self, pull_request: int) -> str | None:
            if not slept:
                serve(0)
            return super().merge_commit(pull_request)

    code, out = run_on(store, _no_sleep, now=AT + timedelta(minutes=10), hub=Slow())
    assert code == ithildin.DONE and "says execution's cancels for this pull are done" in out


def test_a_pull_the_check_refuses_still_reads_for_its_cancels(broker) -> None:
    store = ready(PAPER.name)
    slept: list[float] = []
    sleep = served_by_execution(store, slept)
    code, out = run_on(store, sleep, now=AT, hub=Hub(holds={COMMIT: False}))
    assert code == ithildin.REFUSED and slept == [120.0] and persons(store, PAPER.name) == []
    assert "says execution's cancels for this pull are done" in out
    code, out = run_on(ready(PAPER.name), _no_sleep, now=AT + timedelta(minutes=10), hub=Silent())
    assert code == ithildin.UNSERVED
    assert "no entry says this pull's cancels are done" in out
    assert "Also, the kill switch is pulled and stays pulled, but it is not journaled" in out
    assert "GitHub did not answer" in out


def test_a_wait_stopped_by_the_person_says_the_pull_stands(broker) -> None:
    def stopped(seconds: float) -> None:
        raise KeyboardInterrupt

    code, out = run_on(ready(PAPER.name), stopped, now=AT)
    assert code == ithildin.UNSERVED and "entry 2 journals the pull" in out
    assert "Stopping the wait leaves the pull standing" in out
    assert "the wait was stopped before execution's entry was read" in out


def test_the_modes_with_no_broker_are_the_ones_execution_builds_none_for() -> None:
    from ithildinruntime.execution.brokers.faults import Faults
    from ithildinruntime.runtime.execution_worker import _brokers

    store = Memory()
    of = storage(store, Alarms())
    built = {
        mode
        for mode in (Mode.SHADOW, Mode.PAPER)
        if not isinstance(
            _brokers(mode, store, of, "a", None, "d", "2026-11-03", Faults(), key=lambda: "k"),
            Halt,
        )
    }
    assert REAL_NO_BROKER == {Mode.SHADOW, Mode.PAPER} - built
    assert built == {Mode.SHADOW, Mode.PAPER}


def test_a_pull_on_shadow_waits_for_executions_entry(monkeypatch) -> None:
    """Shadow builds the simulated broker, so a pull there reads the journal for its cancels."""
    monkeypatch.setattr(switches, "_NO_BROKER", REAL_NO_BROKER)
    store = ready()
    slept: list[float] = []
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, Hub(), lambda: AT, writer=WRITER, sleep=slept.append)
    code = ithildin.main(
        ["switch", "pull", "--account", NAME], tools=lambda _: made, out=out, err=err
    )
    assert code == ithildin.UNSERVED and slept == [120.0]
    said = out.getvalue() + err.getvalue()
    assert "no entry says this pull's cancels are done" in said
    assert "builds no broker yet" not in said
    # Shadow's simulated broker has no console, so the step left to a person is another pull.
    (pull,) = persons(store)
    again = (
        f"so pull the switch again with `ithildin switch pull --account {NAME} --name "
        f"{pull.name}`, and tell"
    )
    assert again in said and f"fails the same way, since {NO_SITE}" in said
    assert "at the broker's own console" not in said


# switch clear


def pulled(store: Memory, name: str = "drill-a") -> StoredBlob:
    run(store, "switch", "pull", "--account", NAME, "--name", name, "--reason", f"{name}'s cause")
    return store.head(SWITCH)


def clear(store, name: str = "drill-a", reason: str = "r", hub: Hub | None = None):
    argv = ("switch", "clear", "--account", NAME, "--name", name, "--reason", reason)
    return run(store, *argv, hub=hub)


def test_a_switch_clear_journals_the_clear_of_its_entry_then_deletes_the_last() -> None:
    store = ready()
    pull = pulled(store)
    (nonce,) = nonces(store, "drill-a")
    _, shown, _ = run(store, "status")
    assert f"{NAME} kill switch: pulled, stored 2026-10-01T19:40:00Z," in shown
    assert (
        f"{NAME} kill switch entry drill-a: drill-a's cause (stored 2026-10-01T19:40:00Z, entry 2)"
        in shown
    )
    code, out, err = clear(store, reason="drill over")
    assert (code, err) == (ithildin.DONE, "")
    assert persons(store)[-1] == SwitchClearNamedEntry(
        pull.etag, pull.stored_at, "drill-a", nonce, "drill over", BY
    )
    assert SWITCH not in store.blobs and f"deleted the kill switch at {SWITCH}" in out
    assert "journals the clear of drill-a on the version stored 2026-10-01T19:40:00Z, by " in out
    assert "It ends: drill-a's cause, pulled 2026-12-01T20:00:00Z by the tool's clock" in out
    assert "shadow builds no broker yet" in out
    code, out, err = clear(store, reason="again")
    assert code == ithildin.DONE
    assert f"nothing to do: the kill switch of {NAME} is not pulled" in out
    assert "deleted the kill switch at" not in out + err
    assert len(persons(store)) == 2


def test_two_names_pulled_and_one_cleared_leave_the_switch_pulled_by_the_other() -> None:
    store = ready()
    pulled(store, "a")
    pulled(store, "b")
    read_at = store.head(SWITCH)
    code, out, err = clear(store, "a")
    assert (code, err) == (ithildin.DONE, "")
    assert sorted(body(store)) == ["b"] and SWITCH in store.blobs
    assert "rewrote the kill switch at" in out and "stays pulled by b" in out
    last = persons(store)[-1]
    assert (last.name, last.switch) == ("a", read_at.etag)
    # No cancels line, since the switch stays pulled.
    assert "cancels for this pull" not in out
    code, out, _ = clear(store, "b")
    assert code == ithildin.DONE and SWITCH not in store.blobs


def test_a_clear_of_a_name_that_does_not_stand_names_what_does() -> None:
    store = ready()
    pulled(store, "b")
    before = persons(store)
    code, out, err = clear(store, "a")
    assert (code, err) == (ithildin.DONE, "") and persons(store) == before
    assert "nothing to do: no entry named a stands" in out and "stays pulled by b" in out


def test_a_switch_clear_needs_a_name_and_a_reason() -> None:
    for argv in (
        ("--reason", "r"),
        ("--name", "a"),
        # A clear of every entry is #554's, so the tool takes no `--all`.
        ("--all", "--reason", "r"),
        ("--name", "a", "--all", "--reason", "r"),
    ):
        code, _, err = run(ready(), "switch", "clear", "--account", NAME, *argv)
        assert code == ithildin.USAGE, argv


class RacingClear(Memory):
    """A store where another pull lands between a clear's `head` and `get`, or read and write."""

    def __init__(self, blobs, at: str) -> None:
        super().__init__(blobs)
        self.at = at
        self.armed = False
        self.lands: tuple[str, ...] = ("c",)

    def get(self, key):
        if key == SWITCH and self.armed and self.at == "get":
            self.armed = False
            another(self, "b")
        return super().get(key)

    def replace_if_match(self, key, data, sha256, etag):
        if key == SWITCH and self.armed and self.at == "write":
            self.armed = False
            another(self, *self.lands)
        return super().replace_if_match(key, data, sha256, etag)

    def delete_if_match(self, key, etag):
        if key == SWITCH and self.armed and self.at == "write":
            self.armed = False
            another(self, *self.lands)
        return super().delete_if_match(key, etag)


@pytest.mark.parametrize("at", ["get", "write"])
@pytest.mark.parametrize("others", [(), ("x",)])
def test_a_clear_never_removes_another_names_entry_a_pull_writes_under_it(at, others) -> None:
    store = RacingClear(ready().blobs, at)
    for name in ("a", *others):
        pulled(store, name)
    store.armed = True
    code, out, err = clear(store, "a")
    assert (code, err) == (ithildin.DONE, "") and not store.armed
    assert sorted(body(store)) == sorted({"b" if at == "get" else "c", *others})
    # A lost race on the write journals a try of its own against the version it then writes.
    tries = [p for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]
    assert len(tries) == (2 if at == "write" else 1)
    assert tries[-1].switch != tries[0].switch or at == "get"


class Repulled(Memory):
    """A store where a pull under the name being cleared lands before the clear's write."""

    armed = False

    def replace_if_match(self, key, data, sha256, etag):
        if key == SWITCH and self.armed:
            self.armed = False
            another(self, "a", nonce="cd" * 16)
        return super().replace_if_match(key, data, sha256, etag)


def test_a_pull_under_the_cleared_name_that_lands_after_the_read_is_left_standing() -> None:
    store = Repulled(ready().blobs)
    pulled(store, "a")
    pulled(store, "x")
    store.armed = True
    code, _, err = clear(store, "a")
    assert code == ithildin.REFUSED and "a pull under a landed after this run's first read" in err
    assert nonces(store, "a")[-1] == "cd" * 16 and sorted(body(store)) == ["a", "x"]


class NoDelete(Memory):
    """A store whose delete answers with `answer`, or lets a later write land first."""

    answer: str | None = "503 Slow Down"
    later: bytes | None = None

    def delete_if_match(self, key, etag):
        if self.later is not None:
            self.blobs[key] = self.later
            self.later = None
        elif self.answer is not None:
            raise StoreUnavailable(key, self.answer)
        return super().delete_if_match(key, etag)


class NoWrite(Memory):
    """A store whose delete or rewrite of the switch answers with `answer`."""

    answer: str | None = "503 Slow Down"

    def delete_if_match(self, key, etag):
        if self.answer is not None and key == SWITCH:
            raise StoreUnavailable(key, self.answer)
        return super().delete_if_match(key, etag)

    def replace_if_match(self, key, data, sha256, etag):
        if self.answer is not None and key == SWITCH:
            raise StoreUnavailable(key, self.answer)
        return super().replace_if_match(key, data, sha256, etag)


def test_a_clear_whose_write_gets_no_answer_reads_the_switch_and_writes_again_on_its_tag() -> None:
    store = NoWrite(ready().blobs)
    store.answer = None
    pulled(store)
    calls = []

    def delete_if_match(key, etag):
        calls.append(etag)
        if len(calls) == 1:
            raise StoreUnavailable(key, "503 Slow Down")
        return Memory.delete_if_match(store, key, etag)

    store.delete_if_match = delete_if_match
    code, out, err = clear(store)
    assert (code, err) == (ithildin.DONE, "") and SWITCH not in store.blobs
    assert len(calls) == 2 and calls[0] == calls[1]
    assert len([p for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]) == 1


def test_a_clear_that_died_before_its_write_only_writes_on_the_rerun() -> None:
    store = NoWrite(ready().blobs)
    store.answer = None
    pulled(store)
    store.answer = "403 AccessDenied"
    code, out, err = clear(store)
    assert code == ithildin.REFUSED and SWITCH in store.blobs
    assert "the clear is journaled, but the kill switch" in err and "switch_clearer_arns" in err
    assert "journals the clear of drill-a on the version stored 2026-10-01T19:40:00Z" in out
    store.answer = None
    code, out, _ = clear(store)
    assert code == ithildin.DONE and "already journals the clear of drill-a" in out
    assert SWITCH not in store.blobs
    assert [type(p) for p in persons(store)] == [SwitchPullNamedEntry, SwitchClearNamedEntry]


def test_a_clear_on_a_version_another_names_clear_already_journals_journals_its_own() -> None:
    """An earlier clear of x on this version is no record of a clear of y."""
    store = NoWrite(ready().blobs)
    store.answer = None
    for name in ("x", "y", "z"):
        pulled(store, name)
    store.answer = "403 AccessDenied"
    code, _, _ = clear(store, "x")
    assert code == ithildin.REFUSED and sorted(body(store)) == ["x", "y", "z"]
    store.answer = None
    code, out, _ = clear(store, "y")
    assert code == ithildin.DONE and "already journals" not in out
    assert sorted(body(store)) == ["x", "z"]
    cleared = [p.name for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]
    assert cleared == ["x", "y"]


def test_a_clear_whose_switch_is_deleted_under_its_write_writes_nothing() -> None:
    store = ready()
    pulled(store)

    class Gone(Memory):
        def delete_if_match(self, key, etag):
            raise BlobMissing(key, "gone")

    gone = Gone(store.blobs)
    code, out, _ = clear(gone)
    assert code == ithildin.DONE and "was deleted under this run, so it writes nothing" in out
    assert "deleted the kill switch at" not in out


def test_a_switch_clear_the_release_check_refuses_writes_nothing() -> None:
    store = ready()
    pulled(store)
    code, out, err = clear(store, hub=Hub(holds={COMMIT: False}))
    assert code == ithildin.REFUSED and "does not read switch_clear_named" in err
    assert SWITCH in store.blobs and [type(p) for p in persons(store)] == [SwitchPullNamedEntry]
    assert "journals the clear of" not in out + err
    assert "deleted the kill switch at" not in out + err


@pytest.mark.parametrize(
    ("data", "nonce"),
    [
        (b'{"account": "shadow1", "nonce": "0f", "reason": "r"}', "0f"),
        (b'{"account": "shadow1", "nonce": "0F", "reason": "r"}', None),
        (b'{"nonce": "9A2B-UUID", "reason": "by hand"}', None),
        (b"6F1C-UUID\n", None),
        (b"", None),
        (b"[1]", None),
        (b'"format"', None),
    ],
)
def test_a_body_from_before_named_entries_is_cleared_as_unnamed(data: bytes, nonce) -> None:
    """A body with no lower case hex value of its own takes one from its bytes' SHA-256."""
    nonce = sha256_of(data)[:32] if nonce is None else nonce
    store = ready()
    put(store, SWITCH, data)
    pull = store.head(SWITCH)
    code, out, err = clear(store, UNNAMED)
    assert (code, err) == (ithildin.DONE, "") and SWITCH not in store.blobs
    assert persons(store) == [
        SwitchClearNamedEntry(pull.etag, pull.stored_at, UNNAMED, nonce, "r", BY)
    ]


def test_a_switch_clear_whose_read_of_the_body_fails_journals_and_deletes_nothing() -> None:
    class Unread(Memory):
        def get(self, key):
            if key == SWITCH:
                raise StoreUnavailable(key, "503 SlowDown")
            return super().get(key)

    store = ready()
    pulled(store)
    store = Unread(store.blobs)
    before = persons(store)
    code, out, err = clear(store)
    assert code == ithildin.UNREACHABLE and SWITCH in store.blobs and persons(store) == before
    assert f"{SWITCH} could not be read" in err


def test_a_switch_clear_whose_switch_goes_between_its_reads_says_nothing_to_do() -> None:
    class Gone(Memory):
        def get(self, key):
            if key == SWITCH:
                self.delete_if_match(key, self.head(key).etag)
            return super().get(key)

    store = ready()
    pulled(store)
    store = Gone(store.blobs)
    before = persons(store)
    code, out, err = clear(store)
    assert (code, err) == (ithildin.DONE, "") and persons(store) == before
    assert f"nothing to do: the kill switch of {NAME} is not pulled" in out


def named(store, record) -> None:
    """Journal a record as another checkout or session would."""
    journal = Journal(store, NAME, "f" * 32)
    journal.record(journal.view(), record, NOW)


def test_a_clear_of_the_last_entry_refuses_where_the_journal_names_one_the_body_lacks() -> None:
    """An older checkout's pull replaced the body, so `b`'s entry is gone from it."""
    store = ready()
    pulled(store, "a")
    pulled(store, "b")
    store.blobs[SWITCH] = body_bytes(NAME, {"a": body(store)["a"]})
    before = persons(store)
    code, out, err = clear(store, "a")
    assert code == ithildin.REFUSED and SWITCH in store.blobs and persons(store) == before
    assert "stand under names its body lacks: b, at entry 3" in err
    assert switches.NO_CLEAR in err and "A rerun changes nothing" in err
    _, shown, _ = run(store, "status", "--account", NAME)
    assert "the journal says pulls stand under names the body lacks: b, at entry 3" in shown
    assert switches.NO_CLEAR in shown


@pytest.mark.parametrize("doubt", ["an old clear", "a creating pull"])
def test_a_clear_of_the_last_entry_refuses_where_a_lacking_pull_stands_in_doubt(doubt) -> None:
    """A named pull in a second the store cannot order reads as standing for the clear."""
    store = ready()
    pull = pulled(store)
    nonce = "0f" * 16
    named(store, SwitchPullNamedEntry('"x"', pull.stored_at, "gone", nonce, False, "g", BY))
    if doubt == "an old clear":
        named(store, SwitchClearEntry('"z"', pull.stored_at, "an old clear", BY))
    else:
        named(store, SwitchPullNamedEntry('"z"', pull.stored_at, "drill-b", nonce, True, "b", BY))
        named(store, SwitchClearNamedEntry('"z"', pull.stored_at, "drill-b", nonce, "done", BY))
    before = persons(store)
    code, out, err = clear(store)
    assert code == ithildin.REFUSED and SWITCH in store.blobs and persons(store) == before
    assert "names its body lacks: gone" in err


@pytest.mark.parametrize("unreadable", [False, True])
def test_a_clear_refused_on_a_later_read_names_the_clear_it_journaled_before(
    unreadable: bool,
) -> None:
    class Race(Seconds):
        armed = False

        def replace_if_match(self, key, data, sha256, etag):
            if key == SWITCH and self.armed:
                # A write by hand drops y between this run's read and its rewrite, or
                # leaves a body whose entries cannot be read.
                self.armed = False
                self.blobs[SWITCH] = (
                    b'{"format":2}' if unreadable else body_bytes(NAME, {"x": body(self)["x"]})
                )
                self._stamp(self.head(SWITCH).etag)
            return super().replace_if_match(key, data, sha256, etag)

    store = Race(ready().blobs)
    pulled(store, "x")
    pulled(store, "y")
    store.armed = True
    code, _, err = clear(store, "x")
    assert code == ithildin.REFUSED and not store.armed
    if unreadable:
        assert store.blobs[SWITCH] == b'{"format":2}' and "entries cannot be read" in err
    else:
        assert sorted(body(store)) == ["x"]
    cleared = [p.name for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]
    assert cleared == ["x"] and "journals and deletes nothing" not in err
    assert "deletes nothing and journals nothing more. A clear of x on an earlier version" in err
    assert "stays journaled, and the journal reads it as made" in err


def test_a_clear_whose_number_another_writer_took_names_no_clear_on_a_later_refusal() -> None:
    class Taken(Seconds):
        armed = False

        def create(self, key, data, sha256):
            if key.startswith(f"journal/{NAME}/") and self.armed:
                # Another writer takes the clear's number with a pull under ghost, whose
                # write to the switch an older checkout then dropped.
                self.armed = False
                journal = Journal(self, NAME, WRITER)
                head = self.head(SWITCH)
                ghost = SwitchPullNamedEntry(
                    head.etag, head.stored_at, "ghost", "cd" * 16, False, "ghost cause", BY
                )
                journal.record(journal.view(), ghost, NOW)
            return super().create(key, data, sha256)

    store = Taken(ready().blobs)
    pulled(store, "x")
    store.armed = True
    code, _, err = clear(store, "x")
    assert code == ithildin.REFUSED and not store.armed and sorted(body(store)) == ["x"]
    assert not [p for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]
    assert "this run journals and deletes nothing" in err and "A clear of" not in err


def test_a_clear_of_unnamed_refuses_a_second_body_written_by_hand_after_its_first_read() -> None:
    store = NoDelete(ready().blobs)
    put(store, SWITCH, b"6F1C-UUID\n")
    store.answer, store.later = None, b"9A2B-UUID\n"
    code, _, err = clear(store, UNNAMED)
    assert code == ithildin.REFUSED and store.blobs[SWITCH] == b"9A2B-UUID\n"
    assert "a pull under unnamed landed after this run's first read" in err
    assert "or for a body written by hand, the note its writer sent the owner" in err


class Unheard(Memory):
    """A store whose next write of the switch, once armed, gets no answer after `then` lands."""

    then = staticmethod(lambda store: None)
    armed = False

    def _first(self, key) -> None:
        if key == SWITCH and self.armed:
            self.armed = False
            self.then(self)
            raise StoreUnavailable(key, "503 Slow Down")

    def delete_if_match(self, key, etag):
        self._first(key)
        return super().delete_if_match(key, etag)

    def replace_if_match(self, key, data, sha256, etag):
        self._first(key)
        return super().replace_if_match(key, data, sha256, etag)


@pytest.mark.parametrize("others", [(), ("x",)])
def test_a_clear_whose_write_gets_no_answer_and_finds_its_name_on_a_later_version_tries_again(
    others,
) -> None:
    store = Unheard(ready().blobs)
    for name in ("a", *others):
        pulled(store, name)
    store.then, store.armed = (lambda s: another(s, "b")), True
    code, out, err = clear(store, "a")
    assert (code, err) == (ithildin.DONE, "") and sorted(body(store)) == sorted(["b", *others])
    assert "landed, which a read after a write with no answer shows" not in out
    tries = [p for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]
    assert [t.name for t in tries] == ["a", "a"] and tries[0].switch != tries[1].switch


def test_a_clear_whose_write_gets_no_answer_and_finds_a_later_pull_of_its_name_leaves_it() -> None:
    store = Unheard(ready().blobs)
    pulled(store, "a")
    store.then, store.armed = (lambda s: another(s, "a", nonce="cd" * 16)), True
    code, _, err = clear(store, "a")
    assert code == ithildin.REFUSED and "a pull under a landed after this run's first read" in err
    assert nonces(store, "a")[-1] == "cd" * 16


def test_a_clear_whose_write_gets_no_answer_twice_on_its_tag_ends_unreachable() -> None:
    store = NoWrite(ready().blobs)
    store.answer = None
    pulled(store)
    store.answer = "503 Slow Down"
    code, _, err = clear(store)
    assert code == ithildin.UNREACHABLE and SWITCH in store.blobs
    assert "got no answer twice" in err
    assert len([p for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]) == 1


def test_a_rewrite_with_no_answer_that_finds_the_switch_gone_never_says_it_deleted() -> None:
    store = Unheard(ready().blobs)
    pulled(store, "a")
    pulled(store, "b")
    store.then, store.armed = (lambda s: s.blobs.pop(SWITCH)), True
    code, out, err = clear(store, "a")
    assert code == ithildin.REFUSED and SWITCH not in store.blobs
    assert "is gone, which a read after a rewrite with no answer shows" in err
    assert (
        "another writer deleted it" in err and "trading is no longer stopped by the switch" in err
    )
    assert "deleted the kill switch at" not in out + err


def test_a_delete_with_no_answer_that_landed_says_it_deleted_the_switch() -> None:
    """The guard steps take a clear as made from this phrase."""
    store = Unheard(ready().blobs)
    pulled(store, "a")
    store.then, store.armed = (lambda s: s.blobs.pop(SWITCH)), True
    code, out, err = clear(store, "a")
    assert (code, err) == (ithildin.DONE, "") and SWITCH not in store.blobs
    assert f"deleted the kill switch at {SWITCH}, which a read after a write with no answer" in out


def test_a_delete_with_no_answer_that_finds_a_later_pull_names_what_keeps_the_switch_pulled() -> (
    None
):
    store = Unheard(ready().blobs)
    pulled(store, "a")

    def later(s) -> None:
        s.blobs.pop(SWITCH)
        s.blobs[SWITCH] = body_bytes(NAME, {"b": SwitchEntry((SwitchPull("b", NOW, "cd"),))})

    store.then, store.armed = later, True
    code, out, err = clear(store, "a")
    assert (code, err) == (ithildin.DONE, "") and sorted(body(store)) == ["b"]
    assert (
        "delete of" in out and "a later write pulled the switch again, so it is pulled by b" in out
    )
    assert "deleted the kill switch at" not in out


def test_a_rewrite_with_no_answer_that_landed_names_what_keeps_the_switch_pulled() -> None:
    store = Unheard(ready().blobs)
    pulled(store, "a")
    pulled(store, "b")

    def landed(s) -> None:
        entries = body(s)
        entries.pop("a")
        s.blobs[SWITCH] = body_bytes(NAME, entries)
        another(s, "c")

    store.then, store.armed = landed, True
    code, out, err = clear(store, "a")
    assert (code, err) == (ithildin.DONE, "") and sorted(body(store)) == ["b", "c"]
    assert f"the clear's write to {SWITCH} landed" in out and "stays pulled by b, c" in out
    assert "delete of" not in out


def test_a_rewrite_that_finds_the_switch_deleted_names_the_entries_it_meant_to_keep() -> None:
    class Deleted(Memory):
        def replace_if_match(self, key, data, sha256, etag):
            if key == SWITCH:
                self.blobs.pop(SWITCH)
                raise BlobMissing(key, "gone")
            return super().replace_if_match(key, data, sha256, etag)

    store = ready()
    pulled(store, "a")
    pulled(store, "b")
    store = Deleted(store.blobs)
    code, _, err = clear(store, "a")
    assert code == ithildin.REFUSED and SWITCH not in store.blobs
    assert "trading is no longer stopped by the switch" in err
    assert "The entries this run meant to leave standing are gone too: b. Tell the owner" in err


def test_status_says_when_the_switch_changed_between_its_tag_and_its_body() -> None:
    class Moving(Memory):
        def get(self, key):
            data = super().get(key)
            return data + b" " if key == SWITCH else data

    store = ready()
    pulled(store)
    code, shown, _ = run(Moving(store.blobs), "status", "--account", NAME)
    assert code == ithildin.UNREACHABLE
    assert "kill switch's entries changed while they were read, so the switch reads as" in shown


def test_a_reason_holding_a_control_character_prints_escaped() -> None:
    store = ready()
    pulled(store)
    run(store, "switch", "pull", "--account", NAME, "--name", "b", "--reason", "x\x1b[2Jy")
    _, shown, _ = run(store, "status", "--account", NAME)
    assert "x\\x1b[2Jy" in shown and "\x1b" not in shown
    _, out, _ = clear(store, "b")
    assert "x\\x1b[2Jy" in out and "\x1b" not in out


# strategy off


def test_a_strategy_off_creates_its_switch_journals_it_and_lists_its_orders() -> None:
    store = ready()
    journal = Journal(store, NAME, WRITER)
    order = planned(1, 1, strategy=CHAN)
    other = planned(2, 1, strategy="other")
    for record in (read(), decision(order, other), IntentEntry(3, order), IntentEntry(3, other)):
        add(journal, record)
    code, out, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert (code, err) == (ithildin.DONE, "")
    stored = store.head(OFF)
    assert persons(store) == [
        StrategyOffEntry(CHAN, stored.etag, stored.stored_at, STOP_REASON, BY)
    ]
    assert json.loads(store.blobs[OFF])["strategy"] == CHAN
    assert f"{order.client_order_id} (GLD, 1, Intended)" in out and "No sort runs yet" in out
    assert other.client_order_id not in out
    assert "beside a switch-off already set" not in out
    # Shadow's simulated broker has no console, so only the kill switch cancels what rests.
    assert "the kill switch cancels what rests, since shadow's simulated broker" in out
    assert "broker's console" not in out


def test_a_second_strategy_off_writes_a_version_of_its_own_and_journals_it() -> None:
    store = Ticking(ready().blobs)
    argv = ("strategy", "off", "--account", NAME, "--strategy", CHAN, "--reason")
    run(store, *argv, "first")
    first = store.head(OFF)
    code, out, _ = run(store, *argv, "second")
    second = store.head(OFF)
    assert code == ithildin.DONE and "beside a switch-off already set" in out
    assert first.etag != second.etag
    assert [(p.off, p.stored_at, p.reason) for p in persons(store)] == [
        (first.etag, first.stored_at, "first"),
        (second.etag, second.stored_at, "second"),
    ]


def test_a_strategy_off_after_a_run_that_died_replaces_the_unjournaled_version() -> None:
    store = ready()
    put(store, OFF, b"{}")
    left = store.head(OFF).etag
    code, out, _ = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    stored = store.head(OFF)
    assert code == ithildin.DONE and stored.etag != left
    assert persons(store) == [
        StrategyOffEntry(CHAN, stored.etag, stored.stored_at, STOP_REASON, BY)
    ]


class OffMidDelete(Memory):
    """A store where a person runs `strategy off` just before the switch-on's delete lands."""

    armed = False

    def delete_if_match(self, key, etag):
        if self.armed:
            self.armed = False
            argv = ("strategy", "off", "--account", NAME, "--strategy", CHAN, "--reason", "B")
            assert run(self, *argv)[0] == ithildin.DONE
        return super().delete_if_match(key, etag)


def test_a_strategy_off_inside_a_switch_ons_window_keeps_the_strategy_off() -> None:
    store = OffMidDelete(ready().blobs)
    off(store)
    store.armed = True
    on = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "resume")
    code, _, err = run(store, *on)
    assert code == ithildin.REFUSED and OFF in store.blobs
    assert "a switch-off landed after this run's read" in err
    assert [p.reason for p in persons(store) if isinstance(p, StrategyOffEntry)][-1] == "B"


def test_a_switch_ons_rerun_after_a_later_switch_off_journals_its_own_entry() -> None:
    # The switch-on's first delete gets no answer, and a switch-off lands before the rerun. The
    # rerun reads the new version, so it journals a switch-on of its own naming that version
    # rather than deleting it under the first run's entry.
    store = NoDelete(ready().blobs)
    off(store)
    on = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "resume")
    assert run(store, *on)[0] == ithildin.UNREACHABLE and OFF in store.blobs
    store.answer = None
    argv = ("strategy", "off", "--account", NAME, "--strategy", CHAN, "--reason", "B stops it")
    assert run(store, *argv)[0] == ithildin.DONE
    stands = store.head(OFF)
    code, out, _ = run(store, *on)
    assert code == ithildin.DONE and "only deletes" not in out
    last = persons(store)[-1]
    assert isinstance(last, StrategyOnEntry) and (last.off, last.stored_at) == (
        stands.etag,
        stands.stored_at,
    )


def test_a_strategy_off_the_release_check_refuses_stays_off_unjournaled() -> None:
    store = ready()
    hub = Hub(holds={COMMIT: False})
    code, _, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN, hub=hub)
    assert code == ithildin.REFUSED and OFF in store.blobs and persons(store) == []
    assert f"{CHAN} is off and stays off, but it is not journaled" in err


def test_a_name_of_the_wrong_form_is_refused_before_any_write() -> None:
    store = ready()
    before = dict(store.blobs)
    for command in ("off", "on"):
        code, _, err = run(
            store, "strategy", command, "--account", NAME, "--strategy", "a/b", "--reason", "r"
        )
        assert code == ithildin.REFUSED and "'a/b'" in err
        # Only a stop points at the kill switch, never a person resuming a strategy.
        assert (f"ithildin switch pull --account {NAME}" in err) == (command == "off")
    assert store.blobs == before


# strategy on


def off(store: Memory) -> StoredBlob:
    run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    return store.head(OFF)


def test_a_strategy_on_journals_the_version_it_deletes_then_deletes_it() -> None:
    store = ready()
    version = off(store)
    code, out, err = run(
        store, "strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "checked"
    )
    assert (code, err) == (ithildin.DONE, "")
    assert persons(store)[-1] == StrategyOnEntry(
        CHAN, version.etag, version.stored_at, "checked", BY
    )
    assert OFF not in store.blobs and "not checked" not in out
    code, out, _ = run(
        store, "strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "again"
    )
    assert code == ithildin.DONE and f"is not off on {NAME}, and entry 3 switched it on" in out


def _closing(store: Memory, *orders, left: int = 1) -> Journal:
    """The broker's own trade switched the strategy off, and one decision planned `orders`.

    The trade leaves the strategy `left` shares of GLD.
    """
    journal = Journal(store, NAME, WRITER)
    journal.view()
    seen = add(journal, read())
    given = {"strategy": CHAN, "account": NAME, "read": seen, "switch": True}
    fills = [fill("x::1", "x-1", 1), *([] if left else [fill("x::2", "x-2", -1)])]
    traded = bring_in(journal, *fills, **given)
    if orders:
        named = {"fill": traded, "read": add(journal, read())}
        planned_at = add(journal, close(*orders, strategy=CHAN, **named))
        for order in orders:
            add(journal, IntentEntry(planned_at, order))
    return journal


def test_a_strategy_on_ends_a_close_and_says_the_next_decision_reopens_the_target() -> None:
    store = ready()
    _closing(store)
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    code, out, err = run(store, *argv)
    assert (code, err) == (ithildin.DONE, "") and OFF not in store.blobs
    assert "this ends the close of what the broker's own trade left" in out
    whole = "the next decision that runs it trades from what it still holds to its full target"
    assert f"so once nothing else stops the account, {whole}" in out
    assert Journal(store, NAME).view().closing(CHAN) is None


def test_a_strategy_on_while_the_journal_gives_no_book_still_says_it_ends_the_close() -> None:
    store = ready()
    add(_closing(store), unmatched_fill(fill("x::9", "x-9", 1)))
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    code, out, err = run(store, *argv)
    assert (code, err) == (ithildin.DONE, "")
    assert "this ends the close of what the broker's own trade left" in out


@pytest.mark.parametrize("ended", ["it holds nothing", "a later switch-off"])
def test_a_strategy_on_says_nothing_of_a_close_that_is_already_over(ended: str) -> None:
    store = ready()
    _closing(store, left=0 if ended == "it holds nothing" else 1)
    if ended == "a later switch-off":
        off(store)
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    code, out, _ = run(store, *argv)
    assert code == ithildin.DONE and "this ends the close" not in out
    whole = f"the next decision that runs {CHAN} trades from what it holds to its full target"
    assert f"once nothing else stops the account, {whole}" in out


@pytest.mark.parametrize("working", [False, True])
def test_a_strategy_off_that_ends_a_close_says_nothing_closes_the_rest(working: bool) -> None:
    store = ready()
    _closing(store, *([planned(1, -1, strategy=CHAN)] if working else []))
    code, out, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert (code, err) == (ithildin.DONE, "")
    (line,) = [one for one in out.splitlines() if one.startswith("the close of what the broker")]
    assert "until another trade of the broker's own is confirmed, no decision closes GLD" in line
    turned = f"`ithildin strategy on --account {NAME} --strategy {CHAN} --reason <why>` makes the"
    assert turned in line
    may = (
        "the broker already took may still fill, and `ithildin strategy on` refuses until it ends."
    )
    assert (may in line) == working
    assert ("Leave each order of a close" in out.splitlines()[-1]) == working
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    if working:
        assert run(store, *argv)[0] == ithildin.REFUSED and OFF in store.blobs
    # A second one ends nothing new, and says the same of what is still held.
    assert (
        "no decision closes GLD"
        in run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)[1]
    )


def test_a_strategy_off_that_leaves_nothing_held_says_nothing_of_a_close() -> None:
    store = ready()
    _closing(store, left=0)
    assert "close" not in run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)[1]


def test_a_strategy_off_while_a_fill_is_unmatched_still_says_the_close_is_over() -> None:
    """The journal gives no book then, so the line names no instrument, and the run still ends."""
    store = ready()
    add(_closing(store), unmatched_fill(fill("x::9", "x-9", 1)))
    code, out, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert (code, err) == (ithildin.DONE, "")
    assert "no decision closes anything it still holds" in out


def test_a_strategy_on_with_no_close_says_nothing_of_one() -> None:
    store = ready()
    off(store)
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    assert "close" not in run(store, *argv)[1]


@pytest.mark.parametrize("ended", [False, True])
def test_a_strategy_on_refuses_while_an_order_of_a_close_may_still_fill(ended: bool) -> None:
    store = ready()
    order = planned(1, -1, strategy=CHAN)
    name = order.client_order_id
    journal = _closing(store, order)
    if ended:
        add(journal, AbandonedEntry(name, "the switch held it"))
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    before = len(persons(store))
    code, _, err = run(store, *argv)
    if ended:
        assert code == ithildin.DONE and OFF not in store.blobs
        return
    assert code == ithildin.REFUSED and OFF in store.blobs and len(persons(store)) == before
    assert f"an order of a close at the broker or unanswered: {name}." in err
    assert "Only the kill switch cancels it sooner" in err


def test_a_close_sent_as_a_strategy_on_is_journaled_still_refuses_it(monkeypatch) -> None:
    store = ready()
    order = planned(1, -1, strategy=CHAN)
    (traded,) = _closing(store).view().outside_fills
    real, sent = Journal.record, []

    def record(self, view, entry, *given, **named):
        if isinstance(entry, StrategyOnEntry) and not sent:
            sent.append(order)
            stage = Journal(store, NAME, "e" * 32)
            stage.view()
            closed = close(order, fill=traded, read=add(stage, read()), strategy=CHAN)
            add(stage, IntentEntry(add(stage, closed), order))
        return real(self, view, entry, *given, **named)

    monkeypatch.setattr(Journal, "record", record)
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    code, _, err = run(store, *argv)
    assert sent and code == ithildin.REFUSED and OFF in store.blobs
    assert f"an order of a close at the broker or unanswered: {order.client_order_id}." in err


def test_an_ordinary_order_of_a_strategy_is_no_order_of_a_close() -> None:
    store = ready()
    order = planned(1, 1, strategy=CHAN)
    journal = Journal(store, NAME, WRITER)
    journal.view()
    add(journal, IntentEntry(add(journal, decision(order, read=add(journal, read()))), order))
    off(store)
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    assert run(store, *argv)[0] == ithildin.DONE and OFF not in store.blobs


def test_an_order_of_a_close_that_a_later_trade_ended_still_refuses_the_switch_on() -> None:
    """A trade that is not the broker's own ends the close, and the order may fill all the same."""
    store = ready()
    order = planned(1, -1, strategy=CHAN)
    journal = _closing(store, order)
    seen = add(journal, read())
    given = {"strategy": CHAN, "account": NAME, "read": seen, "switch": True}
    bring_in(journal, fill("x::7", "x-7", 1), source="other", **given)
    assert journal.view().closing(CHAN) is None
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and order.client_order_id in err


def test_another_strategys_close_refuses_no_switch_on() -> None:
    store = ready()
    order = planned(1, -1, strategy="another")
    journal = _closing(store)
    seen = add(journal, read())
    given = {"strategy": "another", "account": NAME, "read": seen}
    traded = bring_in(journal, fill("x::7", "x-7", 1), **given)
    named = {"fill": traded, "read": add(journal, read()), "strategy": "another"}
    add(journal, IntentEntry(add(journal, close(order, **named)), order))
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    assert run(store, *argv)[0] == ithildin.DONE


def test_a_strategy_on_refuses_while_a_strategy_halt_stands() -> None:
    store = ready()
    off(store)
    key = strategy_halt_key(NAME, CHAN, "supervisor", "unclean_stop", AT, 1)
    put(store, key, b"{}")
    code, _, err = run(
        store, "strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r"
    )
    firing = f"{CHAN}/supervisor-unclean_stop-20261001T194000Z-1"
    assert code == ithildin.REFUSED and OFF in store.blobs and len(persons(store)) == 1
    assert f"ithildin halt clear --account {NAME} {firing} --reason <why>" in err


def test_a_strategy_on_passes_a_retirement_and_says_what_ends_it() -> None:
    """Only a newer sample ends a retirement, and its opening needs the strategy switched on."""
    store = ready()
    off(store)
    retired = strategy_halt_key(NAME, CHAN, "supervisor", "retired", AT, 1)
    put(store, retired, b"{}")
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    # Another halt beside it still refuses, and names only itself.
    other = strategy_halt_key(NAME, CHAN, "supervisor", "unclean_stop", AT, 1)
    put(store, other, b"{}")
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and "unclean_stop" in err and "retired" not in err
    del store.blobs[other]
    store._keys = sorted(store.blobs)
    code, out, err = run(store, *argv)
    assert (code, err) == (ithildin.DONE, "") and OFF not in store.blobs
    assert f"{CHAN} still sends no order: {CHAN}/supervisor-retired-20261001T194000Z-1" in out
    assert "the first session of a newer registration's sample ends that" in out
    assert "Not checked: whether main holds one" in out


@pytest.mark.parametrize("case", ["still held", "no book", "nothing left", "ended already"])
def test_a_strategy_on_never_ends_the_close_of_a_retired_strategy(case: str) -> None:
    """Its halt stops every later order, so what the close left would have no exit.

    With nothing left, or a close a later switch-off ended, it switches on as an opening needs.
    """
    store = ready()
    journal = _closing(store, left=0 if case == "nothing left" else 1)
    if case == "no book":
        add(journal, unmatched_fill(fill("x::9", "x-9", 1)))
    if case == "ended already":
        off(store)
    put(store, strategy_halt_key(NAME, CHAN, "supervisor", "retired", AT, 1), b"{}")
    stood = dict(store.blobs)
    code, _, err = run(
        store, "strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r"
    )
    if case in ("nothing left", "ended already"):
        assert (code, err) == (ithildin.DONE, "") and OFF not in store.blobs
        return
    assert code == ithildin.REFUSED and store.blobs == stood
    assert f"trade left {CHAN} is not done" in err and "supervisor-retired" in err
    assert "Leave the strategy off" in err


def test_a_switch_off_that_lands_after_the_ons_read_keeps_the_strategy_off() -> None:
    store = NoDelete(ready().blobs)
    store.answer = None
    off(store)
    store.later = b'{"later":true}'
    code, _, err = run(
        store, "strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r"
    )
    assert code == ithildin.REFUSED and store.blobs[OFF] == b'{"later":true}'
    assert "a switch-off landed after this run's read, so the strategy stays off" in err


def test_a_strategy_on_that_died_before_its_delete_only_deletes_on_the_rerun() -> None:
    store = NoDelete(ready().blobs)
    off(store)
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    assert run(store, *argv)[0] == ithildin.UNREACHABLE
    store.answer = None
    code, out, _ = run(store, *argv)
    assert code == ithildin.DONE and "already journals this switch-on" in out
    assert [type(p) for p in persons(store)] == [StrategyOffEntry, StrategyOnEntry]


def test_a_refused_off_switch_delete_names_who_may() -> None:
    store = NoDelete(ready().blobs)
    store.answer = "403 AccessDenied"
    off(store)
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and "off_switch_clearer_arns" in err


def test_a_strategy_on_the_release_check_refuses_writes_nothing() -> None:
    store = ready()
    off(store)
    hub = Hub(holds={COMMIT: False})
    argv = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    code, _, err = run(store, *argv, hub=hub)
    assert code == ithildin.REFUSED and "does not read strategy_on" in err
    assert OFF in store.blobs and len(persons(store)) == 1


@pytest.mark.parametrize("kind", ["pull", "off"])
def test_a_stop_blob_the_store_cannot_read_back_says_the_stop_stands(kind) -> None:
    argv, key, stands = {
        "pull": (("switch", "pull", "--account", NAME), SWITCH, "is pulled and stays pulled"),
        "off": (
            ("strategy", "off", "--account", NAME, "--strategy", CHAN),
            OFF,
            "stays off",
        ),
    }[kind]

    class Blind(Memory):
        def head(self, at):
            if at == key and at in self.blobs:
                raise StoreUnavailable(at, "503 Slow Down")
            if at not in self.blobs:
                raise BlobMissing(at, "no blob")
            return super().head(at)

    store = Blind(ready().blobs)
    code, _, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and key in store.blobs and persons(store) == []
    assert f"{stands}, but" in err
    assert "could not be read back" in err and "journals each entry at most once" not in err


# A release journals before it deletes, and deletes only the version it journaled


class Journaling(Memory):
    """A store whose next journal append fails with `fail`, or lets a later stop land first."""

    fail: Exception | None = None
    later: tuple[str, bytes] | None = None

    def create(self, key, data, sha256):
        if key.startswith("journal/"):
            if self.later is not None:
                at, body = self.later
                self.blobs[at], self.later = body, None
            if self.fail is not None:
                failure, self.fail = self.fail, None
                raise failure
        return super().create(key, data, sha256)


RELEASES = {
    "switch": (
        ("switch", "clear", "--account", NAME, "--name", "drill-a", "--reason", "r"),
        SWITCH,
    ),
    "strategy": (("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r"), OFF),
}


def stopped(kind: str) -> Journaling:
    store = Journaling(ready().blobs)
    if kind == "switch":
        pulled(store)
    else:
        off(store)
    return store


@pytest.mark.parametrize("kind", sorted(RELEASES))
def test_a_release_whose_entry_is_not_journaled_deletes_nothing(kind: str) -> None:
    argv, key = RELEASES[kind]
    for failure, code in (
        (StoreUnavailable("journal/x", "503 SlowDown"), ithildin.UNREACHABLE),
        (StoreUnavailable("journal/x", "403 AccessDenied"), ithildin.REFUSED),
        (Halt("the fold refuses the entry"), ithildin.REFUSED),
    ):
        store = stopped(kind)
        before = store.blobs[key]
        store.fail = failure
        assert run(store, *argv)[0] == code
        assert store.blobs[key] == before and len(persons(store)) == 1


def test_a_stop_that_lands_while_the_switch_on_journals_stays() -> None:
    argv, key = RELEASES["strategy"]
    store = stopped("strategy")
    store.later = (key, b'{"later":true}')
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and store.blobs[key] == b'{"later":true}'
    assert "now holds a later version" in err


def test_a_pull_that_lands_while_the_clear_journals_stays_and_the_clear_tries_again() -> None:
    argv, key = RELEASES["switch"]
    store = stopped("switch")
    entries = dict(body(store))
    entries["other"] = SwitchEntry((SwitchPull("other's cause", NOW, "ab"),))
    store.later = (key, body_bytes(NAME, entries))
    code, _, err = run(store, *argv)
    assert (code, err) == (ithildin.DONE, "") and sorted(body(store)) == ["other"]
    cleared = [p for p in persons(store) if isinstance(p, SwitchClearNamedEntry)]
    assert len(cleared) == 2 and cleared[0].switch != cleared[1].switch


def test_each_entry_of_two_stops_and_releases_names_its_own_version() -> None:
    store = ready()
    versions = []
    for _ in range(2):
        pull = pulled(store)
        assert run(store, *RELEASES["switch"][0])[0] == ithildin.DONE
        version = off(store)
        assert run(store, *RELEASES["strategy"][0])[0] == ithildin.DONE
        versions += [(pull.etag, pull.stored_at)] * 2 + [(version.etag, version.stored_at)] * 2
    named = [
        (e.switch, e.pulled_at)
        if isinstance(e, SwitchPullNamedEntry | SwitchClearNamedEntry)
        else (
            e.off,
            e.stored_at,
        )
        for e in persons(store)
    ]
    assert len(named) == 8 and named == versions
    assert len(set(named)) == 4


def test_a_strategy_on_refuses_a_strategy_halt_no_clear_can_name() -> None:
    store = ready()
    off(store)
    put(store, f"accounts/{NAME}/strategies/{CHAN}/halts/stray.json", b"{}")
    code, _, err = run(store, *RELEASES["strategy"][0])
    assert code == ithildin.REFUSED and OFF in store.blobs
    assert "a blob no clear can name" in err


class Racing(Hub):
    """A GitHub whose answer lets a second `strategy off` run in the middle of the first."""

    def __init__(self, store: Memory) -> None:
        super().__init__()
        self.store, self.raced = store, False

    def merge_commit(self, pull_request: int) -> str | None:
        if not self.raced:
            self.raced = True
            argv = ("strategy", "off", "--account", NAME, "--strategy", CHAN, "--reason", "second")
            assert run(self.store, *argv)[0] == ithildin.DONE
        return super().merge_commit(pull_request)


def test_two_switch_offs_that_overlap_each_journal_their_own_version() -> None:
    store = ready()
    argv = ("strategy", "off", "--account", NAME, "--strategy", CHAN, "--reason", "first")
    code, _, _ = run(store, *argv, hub=Racing(store))
    stands = store.head(OFF)
    entries = persons(store)
    assert code == ithildin.DONE and [p.reason for p in entries] == ["second", "first"]
    assert (entries[0].off, entries[0].stored_at) == (stands.etag, stands.stored_at)
    assert entries[1].off != stands.etag


# Races and faults another writer causes


class Raced(Memory):
    """A store whose next `replace_if_match` meets `race`: a clear, or another pull, first."""

    race: str | None = None

    def replace_if_match(self, key, data, sha256, etag):
        race, self.race = self.race, None
        if race == "clear":
            del self.blobs[key]
            self._keys.remove(key)
            raise BlobMissing(key, "no blob at the key to rewrite")
        if race == "pull":
            another(self)
            raise StaleTag(key, "the blob carries another tag")
        if race is not None:
            raise StoreUnavailable(key, race)
        return super().replace_if_match(key, data, sha256, etag)


@pytest.mark.parametrize("race", ["clear", "pull"])
def test_a_pull_that_loses_a_race_writes_its_own_version_and_journals_it(race: str) -> None:
    store = Raced(ready().blobs)
    pulled(store)
    store.race = race
    code, _, _ = run(store, "switch", "pull", "--account", NAME, "--name", "b", "--reason", "again")
    stands = store.head(SWITCH)
    assert code == ithildin.DONE and body(store)["b"].pulls[-1].reason == "again"
    assert sorted(body(store)) == (["b"] if race == "clear" else ["b", "drill-a", "other"])
    assert (persons(store)[-1].switch, persons(store)[-1].pulled_at) == (
        stands.etag,
        stands.stored_at,
    )


class Interleaved(Memory):
    """A store that runs `before` once, just ahead of the next journal append."""

    before = None

    def create(self, key, data, sha256):
        if key.startswith("journal/") and self.before is not None:
            hook, self.before = self.before, None
            hook()
        return super().create(key, data, sha256)


def other_writer(store: Memory, record) -> None:
    journal = Journal(store, NAME, "e" * 32)
    journal.record(journal.view(), record, NOW)


def test_a_pull_whose_number_another_writer_takes_with_its_own_entry_journals_once() -> None:
    store = Interleaved(ready().blobs)

    def same() -> None:
        stands = store.head(SWITCH)
        (nonce,) = nonces(store, "a")
        record = SwitchPullNamedEntry(
            stands.etag, stands.stored_at, "a", nonce, True, STOP_REASON, BY
        )
        other_writer(store, record)

    store.before = same
    code, out, _ = run(store, "switch", "pull", "--account", NAME, "--name", "a")
    assert code == ithildin.DONE and len(persons(store)) == 1 and "entry 2 journals" in out


def test_a_pull_whose_number_another_kind_takes_journals_next() -> None:
    store = Interleaved(ready().blobs)
    store.before = lambda: other_writer(store, read())
    code, out, _ = run(store, "switch", "pull", "--account", NAME)
    assert code == ithildin.DONE and len(persons(store)) == 1 and "entry 3 journals" in out


@pytest.mark.parametrize("kind", sorted(RELEASES))
def test_a_release_whose_number_another_run_takes_with_the_same_release_only_deletes(
    kind: str,
) -> None:
    argv, key = RELEASES[kind]
    store = Interleaved(stopped(kind).blobs)

    def same() -> None:
        stands = store.head(key)
        if kind == "switch":
            (nonce,) = nonces(store, "drill-a")
            record = SwitchClearNamedEntry(
                stands.etag, stands.stored_at, "drill-a", nonce, "other", BY
            )
        else:
            record = StrategyOnEntry(CHAN, stands.etag, stands.stored_at, "other", BY)
        other_writer(store, record)

    store.before = same
    code, out, _ = run(store, *argv)
    assert code == ithildin.DONE and key not in store.blobs
    assert "already journals" in out and [p.reason for p in persons(store)][1:] == ["other"]


class Stamped(Memory):
    """A store that says it stored each blob at `at`."""

    at = AT

    def head(self, key):
        found = super().head(key)
        return StoredBlob(found.ref, found.etag, self.at)


def test_a_pull_a_minute_before_the_cutoff_waits_only_to_the_cutoff(broker) -> None:
    store = Stamped(ready(PAPER.name).blobs)
    store.at = AT + timedelta(minutes=9)
    slept: list[float] = []
    code, out = run_on(store, slept.append, now=store.at)
    assert code == ithildin.UNSERVED and slept == [60.0]
    assert "by 2026-10-01T19:50:00+00:00" in out


def test_a_pull_the_session_table_cannot_place_names_the_console_at_once(broker) -> None:
    store = Stamped(ready(PAPER.name).blobs)
    store.at = AT.replace(year=1950)
    code, out = run_on(store, _no_sleep, now=store.at)
    assert code == ithildin.UNSERVED
    assert "the session table cannot say when the cancel cutoff falls" in out


def test_a_halt_of_another_strategy_does_not_keep_this_one_off() -> None:
    store = ready()
    off(store)
    key = strategy_halt_key(NAME, "other", "supervisor", "unclean_stop", AT, 1)
    put(store, key, b"{}")
    assert run(store, *RELEASES["strategy"][0])[0] == ithildin.DONE and OFF not in store.blobs


def test_a_clear_says_whether_executions_cancels_for_the_pull_were_done(broker) -> None:
    for done in (True, False):
        store = ready(PAPER.name)
        slept: list[float] = []
        sleep = served_by_execution(store, slept) if done else slept.append
        run_on(store, sleep, now=AT)
        out, err = io.StringIO(), io.StringIO()
        made = Tools(store, lambda: BY, Hub(), lambda: AT, writer=WRITER, sleep=_no_sleep)
        (pull,) = body(store, PAPER.name)
        argv = ["switch", "clear", "--account", PAPER.name, "--name", pull, "--reason", "r"]
        assert _main_on(PAPER, argv, made, out, err) == ithildin.DONE
        said = out.getvalue()
        assert ("execution's cancels for this pull were done" in said) is done
        assert ("check the broker's own console" in said) is not done


class Vanishing(Memory):
    """A store that deletes `key` right after a write to it, as a racing clear would."""

    key: str | None = None

    def create(self, key, data, sha256):
        tag = super().create(key, data, sha256)
        if key == self.key:
            del self.blobs[key]
            self._keys.remove(key)
        return tag


@pytest.mark.parametrize(
    ("argv", "key", "said"),
    [
        (
            ("switch", "pull", "--account", NAME),
            SWITCH,
            "was deleted before this run read it back, so the switch is clear",
        ),
        (
            ("strategy", "off", "--account", NAME, "--strategy", CHAN),
            OFF,
            f"so {CHAN} is on again",
        ),
    ],
)
def test_a_stop_deleted_before_its_read_back_is_refused_and_journals_nothing(
    argv, key, said
) -> None:
    store = Vanishing(ready().blobs)
    store.key = key
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and said in err and persons(store) == []


def test_a_release_whose_blob_is_gone_before_its_delete_says_so() -> None:
    store = NoDelete(ready().blobs)
    store.answer = None
    off(store)

    class Gone(NoDelete):
        def delete_if_match(self, key, etag):
            del self.blobs[key]
            self._keys.remove(key)
            return super().delete_if_match(key, etag)

    gone = Gone(store.blobs)
    gone.answer = None
    code, out, _ = run(gone, *RELEASES["strategy"][0])
    assert code == ithildin.DONE and "is gone already" in out


# Round 2: what can follow a stop's blob


class Conflicted(Memory):
    """A store whose next write to `key` meets S3's 409, which lands nothing."""

    key: str | None = None
    rewrite: str | None = None

    def create(self, key, data, sha256):
        if key == self.key:
            self.key = None
            raise Conflict(key, "409 ConditionalRequestConflict")
        return super().create(key, data, sha256)

    def replace_if_match(self, key, data, sha256, etag):
        if key == self.rewrite:
            self.rewrite = None
            raise Conflict(key, "409 ConditionalRequestConflict")
        return super().replace_if_match(key, data, sha256, etag)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_rewrite_meets_a_409_tries_again(kind) -> None:
    argv, key, _ = STOPS[kind]
    store = Conflicted(ready().blobs)
    run(store, *argv)
    store.rewrite = key
    assert run(store, *argv)[0] == ithildin.DONE and store.rewrite is None
    stands = store.head(key)
    last = persons(store)[-1]
    named = (last.switch, last.pulled_at) if kind == "pull" else (last.off, last.stored_at)
    assert len(persons(store)) == 2 and named == (stands.etag, stands.stored_at)


@pytest.mark.parametrize(
    ("argv", "key"),
    [
        (("switch", "pull", "--account", NAME), SWITCH),
        (("strategy", "off", "--account", NAME, "--strategy", CHAN), OFF),
    ],
)
def test_a_stop_whose_write_meets_a_409_tries_again(argv, key) -> None:
    store = Conflicted(ready().blobs)
    store.key = key
    assert run(store, *argv)[0] == ithildin.DONE and key in store.blobs
    assert len(persons(store)) == 1


class Unread(Memory):
    """A store that cannot read `key` back, or the journal, once the stop's blob stands."""

    key: str | None = None
    journal = False

    def head(self, key):
        if key == self.key and key in self.blobs:
            raise StoreUnavailable(key, "503 SlowDown")
        return super().head(key)

    def get(self, key):
        stopped = SWITCH in self.blobs or OFF in self.blobs
        if self.journal and stopped and key.startswith("journal/"):
            raise StoreUnavailable(key, "503 SlowDown")
        return super().get(key)


def test_a_pull_that_cannot_be_read_back_on_an_account_with_a_broker_names_the_console(
    broker,
) -> None:
    store = Unread(ready(PAPER.name).blobs)
    store.key = kill_switch_key(PAPER.name)
    code, out = run_on(store, _no_sleep, now=AT)
    assert code == ithildin.UNSERVED and store.key in store.blobs
    assert "could not be read back (503 SlowDown)" in out
    assert "cancel each order still open at the broker's own console" in out


@pytest.mark.parametrize(
    ("argv", "stands", "rerun"),
    [
        (("switch", "pull", "--account", NAME), "stays pulled", "writes and journals a pull"),
        (
            ("strategy", "off", "--account", NAME, "--strategy", CHAN),
            "stays off",
            "writes and journals a switch-off of its own",
        ),
    ],
)
def test_a_stop_whose_journal_cannot_be_read_says_it_stands_unjournaled(
    argv, stands, rerun
) -> None:
    store = Unread(ready().blobs)
    store.journal = True
    code, _, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE
    assert f"{stands}, but it is not journaled: the journal could not be read" in err
    assert rerun in err and "journals each entry at most once" not in err


class Ticking(Memory):
    """A store that gives each write its own stored time, a minute after the last."""

    def __init__(self, blobs=None) -> None:
        super().__init__(blobs)
        self.times: dict[str, object] = {}
        self.tick = AT

    def _stamp(self, key: str) -> None:
        self.tick += timedelta(minutes=1)
        self.times[key] = self.tick

    def create(self, key, data, sha256):
        tag = super().create(key, data, sha256)
        self._stamp(key)
        return tag

    def head(self, key):
        found = super().head(key)
        return StoredBlob(found.ref, found.etag, self.times.get(key, AT))


@pytest.mark.parametrize("kind", sorted(RELEASES))
def test_two_stops_of_the_same_bytes_are_two_versions_each_release_journals(kind: str) -> None:
    argv, key = RELEASES[kind]
    if kind == "switch":
        argv = ("switch", "clear", "--account", NAME, "--name", UNNAMED, "--reason", "r")
    store = Ticking(ready().blobs)
    for reason in ("first", "second"):
        store.create(key, b"{}", "")
        assert run(store, *argv[:-1], reason)[0] == ithildin.DONE and key not in store.blobs
    kinds = SwitchClearNamedEntry | StrategyOnEntry
    released = [p for p in persons(store) if isinstance(p, kinds)]
    assert [p.reason for p in released] == ["first", "second"]


def test_a_switch_off_another_person_journaled_first_names_that_person() -> None:
    store = Interleaved(ready().blobs)
    other = "arn:aws:sts::000000000000:assumed-role/other/session"

    def theirs() -> None:
        stands = store.head(OFF)
        other_writer(store, StrategyOffEntry(CHAN, stands.etag, stands.stored_at, "theirs", other))

    store.before = theirs
    code, out, _ = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert code == ithildin.DONE and [p.reason for p in persons(store)] == ["theirs"]
    assert "already journals the switch-off, by assumed-role/other/session" in out


@pytest.mark.parametrize(
    ("answer", "code"),
    [("503 SlowDown", ithildin.UNREACHABLE), ("403 AccessDenied", ithildin.REFUSED)],
)
def test_a_pull_whose_rewrite_meets_a_store_error_says_the_older_version_may_not_be_in_force(
    answer, code
) -> None:
    store = Raced(ready().blobs)
    pulled(store)
    before = store.blobs[SWITCH]
    store.race = answer
    got, _, err = run(store, "switch", "pull", "--account", NAME, "--reason", "again")
    assert got == code and store.blobs[SWITCH] == before
    # The version standing is the one this run meant to replace, which a release may hold.
    assert (
        "a release may already hold one from before this run, so the switch may not be pulled"
        in err
    )


def test_a_stop_reason_exactly_at_the_limit_is_journaled_whole() -> None:
    at = "x" * REASON_LIMIT
    for argv in (
        ("switch", "pull", "--account", NAME),
        ("strategy", "off", "--account", NAME, "--strategy", CHAN),
    ):
        store = ready()
        assert run(store, *argv, "--reason", at)[0] == ithildin.DONE
        assert [p.reason for p in persons(store)] == [at]


@pytest.mark.parametrize("kind", sorted(STOPS))
@pytest.mark.parametrize(
    ("failure", "code", "said"),
    [
        (
            StoreUnavailable("journal/x", "503 SlowDown"),
            ithildin.UNREACHABLE,
            "does not show it yet, though it may still land",
        ),
        (StoreUnavailable("journal/x", "403 AccessDenied"), ithildin.REFUSED, "was not journaled"),
        (Halt("the fold refuses the entry"), ithildin.REFUSED, "the journal refuses"),
    ],
)
def test_a_stop_whose_own_append_fails_stands_unjournaled(kind, failure, code, said) -> None:
    argv, key, stands = STOPS[kind]
    store = Journaling(ready().blobs)
    store.fail = failure
    got, _, err = run(store, *argv)
    assert got == code and key in store.blobs and persons(store) == []
    assert said in err
    if failure.__class__ is StoreUnavailable and failure.answer.startswith("503"):
        # An append with no answer can still land, so the line does not say it did not.
        assert f"{stands}, but whether it is journaled is not known" in err
        assert "writes and journals a stop of its own" in err and "is not journaled" not in err
    else:
        assert f"{stands}, but it is not journaled" in err
        rerun = f"writes and journals a {'pull' if kind == 'pull' else 'switch-off'} of its own"
        assert rerun in err
    # A store that did not answer gets the stop's own rerun rule, and no other.
    assert "journals each entry at most once" not in err


def test_a_pull_whose_append_fails_still_reads_for_its_cancels(broker) -> None:
    store = Journaling(ready(PAPER.name).blobs)
    store.fail = StoreUnavailable("journal/x", "503 SlowDown")
    slept: list[float] = []
    code, out = run_on(store, served_by_execution(store, slept), now=AT)
    # The cancels were done, so the pull's own failure is what the run ends on.
    assert code == ithildin.UNREACHABLE and slept == [120.0]
    assert "says execution's cancels for this pull are done" in out
    assert "stays pulled, but whether it is journaled is not known" in out


class Broken(Memory):
    """A store whose journal cannot be read once the person's wait is over."""

    broken: Exception | None = None

    def get(self, key):
        if self.broken is not None and key.startswith("journal/"):
            raise self.broken
        return super().get(key)


@pytest.mark.parametrize(
    "failure", [StoreUnavailable("journal/x", "503 SlowDown"), Halt("the fold refuses it")]
)
def test_a_pull_whose_journal_cannot_be_read_at_its_deadline_names_the_console(
    broker, failure
) -> None:
    store = Broken(ready(PAPER.name).blobs)
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        store.broken = failure

    code, out = run_on(store, sleep, now=AT)
    assert code == ithildin.UNSERVED and slept == [120.0]
    assert kill_switch_key(PAPER.name) in store.blobs
    assert "the journal could not be read for execution's entry" in out
    assert "cancel each order still open at the broker's own console" in out


class AlwaysRaced(Memory):
    """A store where every write of `key` meets S3's 409, so none of a run's writes lands."""

    key: str | None = None

    def create(self, key, data, sha256):
        if key == self.key:
            raise Conflict(key, "409 ConditionalRequestConflict")
        return super().create(key, data, sha256)

    def replace_if_match(self, key, data, sha256, etag):
        if key == self.key:
            raise Conflict(key, "409 ConditionalRequestConflict")
        return super().replace_if_match(key, data, sha256, etag)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_every_write_loses_says_whether_a_version_stands(kind) -> None:
    argv, key, _ = STOPS[kind]
    off = "the switch is not pulled" if kind == "pull" else f"{CHAN} is not off"
    store = AlwaysRaced(ready().blobs)
    store.key = key
    code, out, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and key not in store.blobs and persons(store) == []
    assert f"A read shows no version at {key}, so {off}" in err
    never_in_force(kind, NAME, out + err)
    # Other writers answered every try, so the line does not say to wait for the store.
    assert err.rstrip().endswith("Run the command again")
    assert "so this run's write did not land" in err
    store = AlwaysRaced(ready().blobs)
    put(store, key, b"{}")
    store.key = key
    code, out, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and persons(store) == []
    maybe = "the switch may not be pulled" if kind == "pull" else f"{CHAN} may not be off"
    assert f"A read shows a version standing at {key}, but this run cannot tell" in err
    assert f"so {maybe}" in err
    never_in_force(kind, NAME, out + err)


def test_no_line_of_the_four_commands_names_the_callers_aws_account() -> None:
    # A line a person may paste elsewhere names the role and session, never the account number.
    arn = "arn:aws:sts::111122223333:assumed-role/owner/session"
    store = NoDelete(ready().blobs)
    said = []
    for argv in (
        ("switch", "pull", "--account", NAME),
        ("switch", "clear", "--account", NAME, "--reason", "r"),
        ("strategy", "off", "--account", NAME, "--strategy", CHAN),
        ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r"),
    ):
        store.answer = "503 Slow Down"
        said.append(run(store, *argv, caller=lambda: arn))
        store.answer = None
        # The rerun finds its entry already journaled, or the stop's earlier entry, and says who.
        said.append(run(store, *argv, caller=lambda: arn))
        # A release's third run finds nothing standing and names who released it last.
        said.append(run(store, *argv, caller=lambda: arn))
    assert all("111122223333" not in out + err for _, out, err in said)
    assert any("assumed-role/owner/session" in out for _, out, _ in said)


class Unanswered(Memory):
    """A store whose next delete gets no answer: after it lands, before it lands, or before a
    later stop lands."""

    mode: str | None = None

    def delete_if_match(self, key, etag):
        mode, self.mode = self.mode, None
        if mode == "landed":
            super().delete_if_match(key, etag)
        elif mode == "later":
            self.blobs[key] = b'{"later":true}'
        if mode is not None:
            raise StoreUnavailable(key, "503 Slow Down")
        return super().delete_if_match(key, etag)


def test_a_strategy_on_whose_delete_gets_no_answer_reads_the_key_before_anything_more() -> None:
    """The kill switch's clear settles a write with no answer by its own read, tested above."""
    argv, key = RELEASES["strategy"]
    for mode, code, said in (
        ("landed", ithildin.DONE, "a read after a delete with no answer shows is gone"),
        ("lost", ithildin.DONE, "deleted"),
        ("later", ithildin.REFUSED, "now holds a later version"),
    ):
        store = Unanswered(ready().blobs)
        off(store)
        store.mode = mode
        got, out, err = run(store, *argv)
        assert got == code and said in out + err
        assert (key in store.blobs) == (mode == "later")
        assert sum(isinstance(p, StrategyOnEntry) for p in persons(store)) == 1


def earlier_pull_served(store: Memory, name: str) -> None:
    """Journal execution's `switch_done` for a pull earlier than any this test makes."""
    journal = Journal(store, name, WRITER)
    add(journal, read())
    add(journal, SwitchDoneEntry('"earlier"', AT - timedelta(days=1), journal.head().seq))


def test_an_earlier_pulls_switch_done_never_confirms_this_pulls_cancels(broker) -> None:
    store = ready(PAPER.name)
    earlier_pull_served(store, PAPER.name)
    code, out = run_on(store, _no_sleep, now=AT + timedelta(minutes=3))
    assert code == ithildin.UNSERVED and "no entry says this pull's cancels are done" in out


def test_a_clear_never_reads_an_earlier_pulls_switch_done_as_its_own(broker) -> None:
    store = ready(PAPER.name)
    earlier_pull_served(store, PAPER.name)
    key = kill_switch_key(PAPER.name)
    store.create(key, b"{}", "")
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, Hub(), lambda: NOW, writer=WRITER, sleep=_no_sleep)
    argv = ["switch", "clear", "--account", PAPER.name, "--name", UNNAMED, "--reason", "r"]
    assert _main_on(PAPER, argv, made, out, err) == ithildin.DONE
    assert "no entry says this pull's cancels are done, so check the broker" in out.getvalue()


def test_a_switch_ons_rerun_that_only_deletes_still_refuses_a_strategy_halt() -> None:
    store = NoDelete(ready().blobs)
    off(store)
    on = ("strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "r")
    assert run(store, *on)[0] == ithildin.UNREACHABLE and OFF in store.blobs
    store.answer = None
    put(store, strategy_halt_key(NAME, CHAN, "supervisor", "unclean_stop", AT, 1), b"{}")
    code, _, err = run(store, *on)
    assert code == ithildin.REFUSED and OFF in store.blobs
    assert f"{CHAN} has a halt that stands" in err


def test_a_switch_done_for_this_tag_at_another_stored_time_is_not_this_pulls(broker) -> None:
    store = ready(PAPER.name)

    def sleep(seconds: float) -> None:
        journal = Journal(store, PAPER.name, WRITER)
        add(journal, read())
        pull = store.head(kill_switch_key(PAPER.name))
        earlier = pull.stored_at - timedelta(days=1)
        add(journal, SwitchDoneEntry(pull.etag, earlier, journal.head().seq))

    code, out = run_on(store, sleep, now=AT)
    assert code == ithildin.UNSERVED and "no entry says this pull's cancels are done" in out


class Unsure(Memory):
    """A store where a stop's write of `key` gets no answer, after `then` acts on the store."""

    key: str | None = None
    then: str = "nothing"
    answer: str = "503 no answer"

    def _fail(self, key: str) -> None:
        if key != self.key:
            return
        self.key = None
        if self.then == "deleted" and key in self.blobs:
            del self.blobs[key]
            self._keys.remove(key)
        if self.then == "unread":
            self.unread = key
        raise StoreUnavailable(key, self.answer)

    unread: str | None = None

    def create(self, key, data, sha256):
        if self.then not in ("deleted", "rewrite"):
            self._fail(key)
        return super().create(key, data, sha256)

    def replace_if_match(self, key, data, sha256, etag):
        self._fail(key)
        return super().replace_if_match(key, data, sha256, etag)

    def head(self, key):
        if key == self.unread:
            raise StoreUnavailable(key, "503 SlowDown")
        return super().head(key)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_says_it_is_in_force_only_where_a_read_shows_a_version(kind) -> None:
    argv, key, _ = STOPS[kind]
    off = "the switch is not pulled" if kind == "pull" else f"{CHAN} is not off"
    maybe = "the switch may not be pulled" if kind == "pull" else f"{CHAN} may not be off"
    # A release deletes the version this run read while the rewrite gets no answer.
    store = Unsure(ready().blobs)
    run(store, *argv)
    store.key, store.then = key, "deleted"
    code, out, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and key not in store.blobs
    said = f"rewrite of {key} got no answer (503 no answer). A read shows no version at {key}"
    assert f"{said}, so {off}" in err
    assert err.rstrip().endswith("Run the command again once the store answers")
    never_in_force(kind, NAME, out + err)
    # The first write gets no answer, and the read of the key gets none either.
    store = Unsure(ready().blobs)
    store.key, store.then = key, "unread"
    code, out, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and f"so {maybe}. Run `ithildin status" in err
    never_in_force(kind, NAME, out + err)
    # The first write is refused by policy, and nothing stands.
    store = Unsure(ready().blobs)
    store.key, store.answer = key, "403 AccessDenied"
    code, out, err = run(store, *argv)
    assert code == ithildin.REFUSED and key not in store.blobs
    assert "refused this login's create" in err and f"so {off}" in err
    never_in_force(kind, NAME, out + err)
    assert "a rerun under it gets the same answer" in err


class Landed(Journaling):
    """A store whose next journal append lands and then answers 503."""

    landed = False

    def create(self, key, data, sha256):
        if key.startswith("journal/") and self.landed:
            self.landed = False
            super().create(key, data, sha256)
            raise StoreUnavailable(key, "503 SlowDown")
        return super().create(key, data, sha256)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_append_landed_without_an_answer_reads_the_journal_to_say_so(kind) -> None:
    argv, _, _ = STOPS[kind]
    store = Landed(ready().blobs)
    store.landed = True
    code, out, _ = run(store, *argv)
    assert code == ithildin.DONE and len(persons(store)) == 1
    assert "entry 2 journals" in out


class Afterwards(Memory):
    """A store whose journal reads fail once a stop's entry is appended."""

    def get(self, key):
        stored = any(k.startswith("journal/") and k.endswith("0000002.json") for k in self.blobs)
        if key.startswith("journal/") and stored:
            raise StoreUnavailable(key, "503 SlowDown")
        return super().get(key)


class LandedUnread(Afterwards):
    """A store whose journal append lands, answers 503, and whose journal then cannot be read."""

    def create(self, key, data, sha256):
        tag = super().create(key, data, sha256)
        if key.startswith("journal/"):
            raise StoreUnavailable(key, "503 SlowDown")
        return tag


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_append_got_no_answer_and_cannot_be_read_says_it_does_not_know(kind) -> None:
    argv, key, stands = STOPS[kind]
    store = LandedUnread(ready().blobs)
    code, _, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and key in store.blobs
    assert f"{stands}, but whether it is journaled is not known" in err
    assert "is not journaled:" not in err


def unreadable_after_the_entry(monkeypatch) -> None:
    """Make the journal's view halt once a person's entry, number 2, is stored."""
    real = Journal.view

    def view(self):
        found = real(self)
        if found.persons:
            raise Halt("the journal holds a kind this release does not read")
        return found

    monkeypatch.setattr(Journal, "view", view)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_reread_after_an_unanswered_append_halts_says_it_does_not_know(
    kind, monkeypatch
) -> None:
    argv, key, stands = STOPS[kind]
    store = Landed(ready().blobs)
    store.landed = True
    unreadable_after_the_entry(monkeypatch)
    code, _, err = run(store, *argv)
    # The store answered, and a rerun meets the same halt, so it refuses.
    assert code == ithildin.REFUSED and key in store.blobs
    assert f"{stands}, but whether it is journaled is not known" in err
    assert "update the checkout" in err


def test_a_paper_pull_whose_reread_halts_still_names_the_console(broker, monkeypatch) -> None:
    store = Landed(ready(PAPER.name).blobs)
    store.landed = True
    unreadable_after_the_entry(monkeypatch)
    code, out = run_on(store, _no_sleep, now=AT + timedelta(minutes=3))
    assert code == ithildin.UNSERVED and "whether it is journaled is not known" in out
    assert "cancel each order still open at the broker's own console" in out


def test_a_journaled_switch_off_whose_listing_halts_is_refused_and_says_update(
    monkeypatch,
) -> None:
    store = ready()
    unreadable_after_the_entry(monkeypatch)
    code, out, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert code == ithildin.REFUSED and "entry 2 journals the switch-off" in out
    assert "update the checkout" in err


def test_a_switch_off_journaled_before_its_orders_cannot_be_listed_says_it_is_journaled() -> None:
    store = Afterwards(ready().blobs)
    code, out, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert code == ithildin.UNREACHABLE and "entry 2 journals the switch-off" in out
    assert f"{CHAN} is off and stays off, and entry 2 journals it, but its open orders" in err
    assert "not journaled" not in err


def test_a_switch_off_a_later_switch_off_replaced_before_its_read_journals_nothing() -> None:
    class ReplacedOff(Memory):
        def create(self, key, data, sha256):
            tag = super().create(key, data, sha256)
            if key == OFF:
                self.blobs[key] = b'{"later":true}'
            return tag

    store = ReplacedOff(ready().blobs)
    code, out, _ = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert code == ithildin.DONE and persons(store) == []
    assert "a later switch-off replaced this run's version" in out
    assert f"{CHAN} stays off by that later version" in out


class Settling(Memory):
    """A store whose next delete gets no answer, then whose lookup is unread or races a stop."""

    then: str | None = None

    def delete_if_match(self, key, etag):
        then, self.then = self.then, None
        if then == "unread":
            self.unread = key
            raise StoreUnavailable(key, "503 Slow Down")
        if then == "raced":
            self.race = key
            raise StoreUnavailable(key, "503 Slow Down")
        if getattr(self, "race", None) == key:
            self.race = None
            self.blobs[key] = b'{"later":true}'
            raise StaleTag(key, "the blob carries another tag")
        return super().delete_if_match(key, etag)

    unread: str | None = None

    def head(self, key):
        if key == self.unread:
            raise StoreUnavailable(key, "503 SlowDown")
        return super().head(key)


def test_a_strategy_on_whose_lookup_cannot_settle_its_delete_never_says_it_is_done() -> None:
    argv, key = RELEASES["strategy"]
    store = Settling(ready().blobs)
    off(store)
    store.then = "unread"
    code, _, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and key in store.blobs
    assert "may not have been deleted" in err and "from the journal entry that names it" in err
    assert "ithildin status" not in err
    store = Settling(ready().blobs)
    off(store)
    store.then = "raced"
    code, out, err = run(store, *argv)
    assert code == ithildin.REFUSED and store.blobs[key] == b'{"later":true}'
    assert "now holds a later version" in err
    # A lookup that finds a later stop never says it deleted, though the delete with no answer
    # may have landed first.
    assert "deleted " not in out + err


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_first_write_gets_no_answer_says_it_may_still_land(kind) -> None:
    argv, key, _ = STOPS[kind]
    maybe = "the switch may not be pulled" if kind == "pull" else f"{CHAN} may not be off"
    store = Unsure(ready().blobs)
    store.key = key
    code, out, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and key not in store.blobs and persons(store) == []
    assert f"create of {key} got no answer (503 no answer). A read shows no version at {key}" in err
    assert f"but the write may still land, so {maybe}" in err
    never_in_force(kind, NAME, out + err)
    assert f"Run `ithildin status --account {NAME}` to read whether it stands" in err


@pytest.mark.parametrize("kind", sorted(RELEASES))
def test_a_release_whose_second_delete_finds_the_blob_gone_says_it_is_deleted(kind) -> None:
    argv, key = RELEASES[kind]

    class Twice(Memory):
        silent = True

        def delete_if_match(self, key, etag):
            if self.silent:
                self.silent = False
                raise StoreUnavailable(key, "503 Slow Down")
            # Another run's delete of the same version landed between the read and this one.
            super().delete_if_match(key, etag)
            raise BlobMissing(key, "no blob")

    store = Twice(ready().blobs)
    pulled(store) if kind == "switch" else off(store)
    code, out, _ = run(store, *argv)
    assert code == ithildin.DONE and key not in store.blobs
    gone = "was deleted under this run" if kind == "switch" else "a read after a delete with no"
    assert gone in out


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_journal_holds_a_kind_this_checkout_cannot_read_says_update(
    kind, monkeypatch
) -> None:
    argv, key, stands = STOPS[kind]

    def unread(self):
        raise Halt("the journal holds a kind this release does not read")

    store = ready()
    monkeypatch.setattr(Journal, "view", unread)
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and key in store.blobs
    assert f"{stands}, but it is not journaled" in err and "update the checkout" in err


class Losing(Memory):
    """A store where the first `losses` writes of `key` meet S3's 409, counting every write."""

    key: str | None = None
    losses = 0
    writes = 0

    def _write(self, key: str) -> None:
        if key == self.key:
            self.writes += 1
            if self.writes <= self.losses:
                raise Conflict(key, "409 ConditionalRequestConflict")

    def create(self, key, data, sha256):
        self._write(key)
        return super().create(key, data, sha256)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_tries_its_write_eight_times_and_no_more(kind) -> None:
    argv, key, _ = STOPS[kind]
    store = Losing(ready().blobs)
    store.key, store.losses = key, 7
    assert run(store, *argv)[0] == ithildin.DONE and store.writes == 8 and key in store.blobs
    store = Losing(ready().blobs)
    store.key, store.losses = key, 8
    code, _, err = run(store, *argv)
    assert code == ithildin.UNREACHABLE and store.writes == 8 and key not in store.blobs
    assert "8 times in a row" in err


def test_a_pull_on_an_account_with_a_broker_whose_write_is_unsure_names_the_console(
    broker,
) -> None:
    # Exit 4 means a pull stands, so a write that may not have landed keeps its own code, and
    # a refused write that left nothing standing keeps its refusal.
    for answer, code in (
        ("503 no answer", ithildin.UNREACHABLE),
        ("403 AccessDenied", ithildin.REFUSED),
    ):
        store = Unsure(ready(PAPER.name).blobs)
        store.key, store.answer = kill_switch_key(PAPER.name), answer
        got, out = run_on(store, _no_sleep, now=AT)
        assert got == code and got != ithildin.UNSERVED
        assert "cancel each order still open at the broker's own console" in out
        # The pull's own refusal names the kill switch written by hand, where none stands.
        assert f"Meanwhile, {switches._console(PAPER, stands=False)}" in out
        assert (
            "Meanwhile, where no kill switch stands at accounts/paper1/switch.json, or whether one "
            "does cannot be told, write the kill switch blob by hand" in out
        )


def test_a_pull_on_shadow_that_is_unsure_or_unread_names_its_step(monkeypatch) -> None:
    """Shadow's simulated broker has no console, so a pull it cannot confirm names its own step.

    A write that was refused or may not have landed meets the same store on a
    rerun, so it names the switch written by hand. A pull that stands names
    another pull.
    """
    monkeypatch.setattr(switches, "_NO_BROKER", REAL_NO_BROKER)
    again = f"Meanwhile, pull the switch again with `ithildin switch pull --account {NAME}"
    by_hand = (
        f"Meanwhile, where no kill switch stands at {SWITCH}, or whether one does cannot be told, "
        "write the kill switch blob by hand under the owner's role"
    )
    for answer, code in (
        ("503 no answer", ithildin.UNREACHABLE),
        ("403 AccessDenied", ithildin.REFUSED),
    ):
        store = Unsure(ready().blobs)
        store.key, store.answer = SWITCH, answer
        got, out, err = run(store, "switch", "pull", "--account", NAME)
        said = out + err
        assert got == code and by_hand in said and "tell the owner" in said
        assert (
            f"{by_hand}, the one person's credential shadow's bucket admits, as the two rules "
            "docs/what-a-person-runs.md gives under `ithildin switch pull` for when the tool "
            "cannot run say. Then, whether or not the kill switch stands, tell the owner what "
            "was written, or, where a kill switch stood and nothing was written, that this stop "
            "holds no entry in it, so a clear of the entries that stand ends this stop too, since "
            f"{NO_SITE}"
        ) in said
        assert "operator" not in said
        assert again not in said and "console" not in said
    store = Unread(ready().blobs)
    store.key = SWITCH
    got, out, err = run(store, "switch", "pull", "--account", NAME, "--name", "drill-a")
    assert got == ithildin.UNSERVED and "could not be read back" in out + err
    assert f"{again} --name drill-a`" in out + err and "console" not in out + err


@pytest.mark.parametrize(
    ("broker_built", "where"),
    # NAME is shadow's account, whose simulated broker has no console, so the step says so.
    [(False, "no order rests there"), (True, NO_SITE)],
)
def test_a_journaled_switch_off_whose_orders_cannot_be_listed_says_where_they_are(
    broker_built, where, monkeypatch
) -> None:
    if broker_built:
        monkeypatch.setattr(switches, "_NO_BROKER", frozenset())
    store = Afterwards(ready().blobs)
    code, _, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert code == ithildin.UNREACHABLE and where in err and "ithildin status" not in err
    # On shadow the kill switch alone cancels what rests, so the line names it.
    assert (f"ithildin switch pull --account {NAME}" in err) is broker_built


def test_a_journaled_switch_off_on_paper_whose_orders_cannot_be_listed_names_the_console(
    broker,
) -> None:
    store = Afterwards(ready(PAPER.name).blobs)
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, Hub(), lambda: NOW, writer=WRITER, sleep=_no_sleep)
    argv = ["strategy", "off", "--account", PAPER.name, "--strategy", CHAN]
    assert _main_on(PAPER, argv, made, out, err) == ithildin.UNREACHABLE
    said = err.getvalue()
    assert (
        "Meanwhile, read what rests at the broker's own console, and stop the whole account with "
        f"`ithildin switch pull --account {PAPER.name}`, which cancels it or says to cancel it "
        "there. A cancel at the console alone leaves the account halted until a kill switch pull "
        "settles it"
    ) in said and NO_SITE[1:] not in said


def test_a_switch_off_on_paper_says_what_a_cancel_at_the_console_alone_leads_to(broker) -> None:
    out, err = io.StringIO(), io.StringIO()
    made = Tools(ready(PAPER.name), lambda: BY, Hub(), lambda: NOW, writer=WRITER, sleep=_no_sleep)
    argv = ["strategy", "off", "--account", PAPER.name, "--strategy", CHAN]
    assert (_main_on(PAPER, argv, made, out, err), err.getvalue()) == (ithildin.DONE, "")
    assert (
        "the kill switch cancels what rests. A cancel at the broker's console alone leaves the "
        "account halted until a kill switch pull settles it"
    ) in out.getvalue()


def test_a_stops_tag_read_that_is_refused_says_it_was_the_read() -> None:
    class Unreadable(Memory):
        def head(self, key):
            if key == SWITCH and key in self.blobs:
                raise StoreUnavailable(key, "403 AccessDenied")
            return super().head(key)

    store = Unreadable(ready().blobs)
    store.create(SWITCH, b"{}", "")
    code, _, err = run(store, "switch", "pull", "--account", NAME)
    assert code == ithildin.REFUSED and "the store refused this login's read of it" in err
    assert "(403 AccessDenied)" in err and "is not recorded" in err


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_tag_read_meets_a_clear_writes_again(kind) -> None:
    argv, key, _ = STOPS[kind]

    class Cleared(Memory):
        armed = False

        def head(self, at):
            if self.armed and at == key:
                # A release deletes the version between this run's create and its tag read.
                self.armed = False
                del self.blobs[at]
                self._keys.remove(at)
            return super().head(at)

    store = Cleared(ready().blobs)
    run(store, *argv)
    store.armed = True
    assert run(store, *argv)[0] == ithildin.DONE
    stands = store.head(key)
    last = persons(store)[-1]
    named = (last.switch, last.pulled_at) if kind == "pull" else (last.off, last.stored_at)
    assert named == (stands.etag, stands.stored_at)


def test_a_switch_off_on_paper_whose_write_is_unsure_names_the_console(broker) -> None:
    """A broker with a console has it named beside the kill switch, with no shadow step."""
    for answer, then, want in (
        ("503 no answer", "unread", ithildin.UNREACHABLE),
        ("403 AccessDenied", "nothing", ithildin.REFUSED),
    ):
        store = Unsure(ready(PAPER.name).blobs)
        store.key, store.then, store.answer = off_switch_key(PAPER.name, CHAN), then, answer
        out, err = io.StringIO(), io.StringIO()
        made = Tools(store, lambda: BY, Hub(), lambda: NOW, writer=WRITER, sleep=_no_sleep)
        argv = ["strategy", "off", "--account", PAPER.name, "--strategy", CHAN]
        assert _main_on(PAPER, argv, made, out, err) == want
        said = err.getvalue()
        assert NO_SITE[1:] not in said
        if want == ithildin.REFUSED:
            # A pull under the same login meets the same refusal, so the hand step comes first,
            # after a read of the kill switch, which this run never read.
            step = (
                f"Meanwhile, read whether the kill switch stands with `ithildin status --account "
                f"{PAPER.name}`, and {switches._console(PAPER, stands=False)}"
            )
            assert step in said
            assert "where no kill switch stands at accounts/paper1/switch.json" in said
            by_hand = said.index("write the kill switch blob by hand under the owner's role")
            assert said.index("the broker's own console") > by_hand
            assert "ithildin switch pull --account" not in said.split("Meanwhile, ")[-1][:80]
        else:
            stop = f"ithildin switch pull --account {PAPER.name}`, or cancel what rests at the"
            assert stop in said and "which leaves the account halted until a kill switch" in said


def test_a_switch_off_on_an_account_with_a_broker_whose_write_is_unsure_names_a_fallback(
    broker,
) -> None:
    # A failure keeps its own code, a refusal 1 and no answer 3, and still names the fallback.
    for answer, then, want in (
        ("503 no answer", "unread", ithildin.UNREACHABLE),
        ("403 AccessDenied", "nothing", ithildin.REFUSED),
    ):
        store = Unsure(ready().blobs)
        store.key, store.then, store.answer = OFF, then, answer
        code, _, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
        assert code == want
        # The stop ends its sentence, and shadow's step stands as a sentence of its own.
        assert f"ithildin switch pull --account {NAME}`. {NO_SITE[0].upper()}{NO_SITE[1:]}" in err
        assert "broker's own console" not in err


@pytest.mark.parametrize("kind", sorted(STOPS))
@pytest.mark.parametrize("first", [True, False])
def test_a_stop_whose_unanswered_write_landed_proves_it_by_its_checksum_and_journals_it(
    kind, first
) -> None:
    # The write lands and then answers 503. The stored checksum is this run's body's, whose
    # random value no other run shares, so the run knows the write is its own.
    argv, key, _ = STOPS[kind]

    class LandedSilent(Memory):
        armed = False

        def create(self, at, data, sha256):
            tag = super().create(at, data, sha256)
            if self.armed and at == key:
                self.armed = False
                raise StoreUnavailable(at, "503 no answer")
            return tag

        def replace_if_match(self, at, data, sha256, etag):
            tag = super().replace_if_match(at, data, sha256, etag)
            if self.armed and at == key:
                self.armed = False
                raise StoreUnavailable(at, "503 no answer")
            return tag

    store = LandedSilent(ready().blobs)
    if not first:
        run(store, *argv)
    store.armed = True
    code, out, _ = run(store, *argv)
    stands = store.head(key)
    last = persons(store)[-1]
    named = (last.switch, last.pulled_at) if kind == "pull" else (last.off, last.stored_at)
    assert code == ithildin.DONE and named == (stands.etag, stands.stored_at)
    assert len(persons(store)) == (1 if first else 2)
    beside = "beside the entries" if kind == "pull" else "already set"
    assert (beside in out) == (not first)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_lost_rewrite_that_finds_the_older_version_never_says_the_stop_is_in_force(kind) -> None:
    argv, key, _ = STOPS[kind]
    maybe = "the switch may not be pulled" if kind == "pull" else f"{CHAN} may not be off"
    store = Unsure(ready().blobs)
    run(store, *argv)
    store.key = key
    store.then = "rewrite"
    code, out, err = run(store, *argv)
    assert (
        code == ithildin.UNREACHABLE
        and f"may already hold one from before this run, so {maybe}" in err
    )
    never_in_force(kind, NAME, out + err)


class NoConfirm(Memory):
    """A store where, once armed, the read of the tag gets no answer or the create is refused."""

    key: str | None = None
    step = "tag"
    armed = False

    def head(self, at):
        if self.armed and self.step == "tag" and at == self.key:
            self.armed = False
            raise StoreUnavailable(at, "503 SlowDown")
        return super().head(at)

    def create(self, at, data, sha256):
        if self.armed and self.step == "create" and at == self.key:
            self.armed = False
            raise StoreUnavailable(at, "403 AccessDenied")
        return super().create(at, data, sha256)


# Each way a stop's write goes unconfirmed that the tests above drive on shadow: the store, and
# whether a run of the stop that lands comes first.
UNCONFIRMED = {
    "every write loses": (lambda b: AlwaysRaced(b), {}, False),
    "every write loses over a version": (lambda b: AlwaysRaced(b), {"over": True}, False),
    "a release deletes the version read": (lambda b: Unsure(b), {"then": "deleted"}, True),
    "the write and its read get no answer": (lambda b: Unsure(b), {"then": "unread"}, False),
    "the create is refused": (lambda b: Unsure(b), {"answer": "403 AccessDenied"}, False),
    "the create gets no answer": (lambda b: Unsure(b), {}, False),
    "the rewrite gets no answer": (lambda b: Unsure(b), {"then": "rewrite"}, True),
    "the tag read gets no answer": (lambda b: NoConfirm(b), {"armed": True}, True),
    "the create is refused over a version": (
        lambda b: NoConfirm(b),
        {"armed": True, "step": "create"},
        True,
    ),
}


def run_at(place: Account | None, store, *argv: str):
    """Run one command on shadow1, or on `place` with a broker whose wait returns at once."""
    if place is None:
        return run(store, *argv)
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, Hub(), lambda: NOW, writer=WRITER, sleep=lambda _: None)
    code = _main_on(place, list(argv), made, out, err)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("fault", sorted(UNCONFIRMED))
@pytest.mark.parametrize("kind", sorted(STOPS))
@pytest.mark.parametrize("place", ["shadow", "paper"])
def test_no_stop_whose_write_is_unconfirmed_says_it_is_in_force(
    monkeypatch, place, kind, fault
) -> None:
    """Each unconfirmed write, on shadow and on paper, whose line adds the broker's console."""
    account = PAPER if place == "paper" else None
    name = PAPER.name if account else NAME
    # Both run as released, so shadow's step for a person is the one checked, not the
    # bare line of a mode with no broker, which no account takes.
    monkeypatch.setattr(switches, "_NO_BROKER", REAL_NO_BROKER)
    if kind == "pull":
        argv, key = ("switch", "pull", "--account", name), kill_switch_key(name)
    else:
        argv = ("strategy", "off", "--account", name, "--strategy", CHAN)
        key = off_switch_key(name, CHAN)
    build, sets, first = UNCONFIRMED[fault]
    store = build(ready(name).blobs)
    if first:
        run_at(account, store, *argv)
    if sets.get("over"):
        put(store, key, b"{}")
    store.key = key
    for attribute, value in sets.items():
        if attribute != "over":
            setattr(store, attribute, value)
    code, out, err = run_at(account, store, *argv)
    assert code in (ithildin.UNREACHABLE, ithildin.REFUSED), (code, out, err)
    assert "Meanwhile, " in err, err
    assert ("broker's own console" in out + err) is (account is not None)
    never_in_force(kind, name, out + err)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stops_append_that_meets_a_409_tries_again(kind) -> None:
    argv, key, _ = STOPS[kind]
    store = Journaling(ready().blobs)
    store.fail = Conflict("journal/x", "409 ConditionalRequestConflict")
    assert run(store, *argv)[0] == ithildin.DONE and len(persons(store)) == 1


@pytest.mark.parametrize("kind", sorted(STOPS))
@pytest.mark.parametrize("step", ["read of the tag", "create"])
def test_a_stop_that_cannot_confirm_its_write_never_says_it_is_in_force(kind, step) -> None:
    # The tag read gets no answer, or the create is refused, after a version from before this
    # run stood. This run wrote nothing, so a release may hold what stands.
    argv, key, _ = STOPS[kind]
    maybe = "the switch may not be pulled" if kind == "pull" else f"{CHAN} may not be off"

    class Unconfirmed(Memory):
        armed = False

        def head(self, at):
            if self.armed and step == "read of the tag" and at == key:
                self.armed = False
                raise StoreUnavailable(at, "503 SlowDown")
            return super().head(at)

        def create(self, at, data, sha256):
            if self.armed and step == "create" and at == key:
                self.armed = False
                raise StoreUnavailable(at, "403 AccessDenied")
            return super().create(at, data, sha256)

    store = Unconfirmed(ready().blobs)
    run(store, *argv)
    store.armed = True
    code, out, err = run(store, *argv)
    assert code in (ithildin.UNREACHABLE, ithildin.REFUSED) and f"so {maybe}" in err
    assert "journals a stop of its own" not in err
    never_in_force(kind, NAME, out + err)


@pytest.mark.parametrize("kind", sorted(STOPS))
def test_a_stop_whose_reread_after_an_unanswered_append_is_refused_refuses(kind) -> None:
    argv, key, stands = STOPS[kind]

    class RefusedRead(Landed):
        def get(self, at):
            if at.startswith("journal/") and any(
                k.startswith("journal/") and k.endswith("0000002.json") for k in self.blobs
            ):
                raise StoreUnavailable(at, "403 AccessDenied")
            return super().get(at)

    store = RefusedRead(ready().blobs)
    store.landed = True
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and key in store.blobs
    assert f"{stands}, but whether it is journaled is not known" in err
    assert "refused the read of the journal" in err


# What #474 adds: the tool opens the account's session before a stop writes, so a stop whose
# session does not open has written nothing, and says so, adding the broker's console on an
# account with a broker.

UNOPENED = "the role was not opened (ExpiredToken)"


def unopened_tools(place: Account) -> Tools:
    raise Unreachable(UNOPENED)


def unopened_stop(name: str, account: str = NAME) -> str:
    argv = [account if part == NAME else part for part in STOPS[name][0]]
    out, err = io.StringIO(), io.StringIO()
    assert ithildin.main(argv, tools=unopened_tools, out=out, err=err) == ithildin.UNREACHABLE
    assert out.getvalue() == ""
    return err.getvalue()


WHAT = {"pull": "this run did not pull the switch", "off": f"this run did not turn {CHAN} off"}


@pytest.mark.parametrize("name", ["pull", "off"])
def test_a_stop_on_shadow_whose_session_does_not_open_says_this_run_wrote_nothing(
    name: str, monkeypatch
) -> None:
    """The session's line names its cure, and a write by hand needs the same sign-in."""
    monkeypatch.setattr(switches, "_NO_BROKER", REAL_NO_BROKER)
    assert unopened_stop(name) == (
        f"ithildin: not reached: {UNOPENED}. Nothing was written, so {WHAT[name]}\n"
    )


@pytest.mark.parametrize(
    ("name", "step"), [("pull", switches._CONSOLE), ("off", switches._RESTING)]
)
def test_a_stop_on_an_account_with_a_broker_names_the_brokers_console(
    name: str, step: str, monkeypatch
) -> None:
    monkeypatch.setattr(switches, "_NO_BROKER", frozenset())
    assert unopened_stop(name, "paper1") == (
        f"ithildin: not reached: {UNOPENED}. Nothing was written, so {WHAT[name]}. "
        f"Meanwhile, {step}\n"
    )


@pytest.mark.parametrize("name", ["pull", "off"])
def test_a_stop_on_an_account_with_no_broker_names_no_console(name: str, monkeypatch) -> None:
    monkeypatch.setattr(switches, "_NO_BROKER", frozenset({Mode.PAPER}))
    assert unopened_stop(name, "paper1") == (
        f"ithildin: not reached: {UNOPENED}. Nothing was written, so {WHAT[name]}\n"
    )


@pytest.mark.parametrize(
    ("name", "step"), [("pull", switches._CONSOLE), ("off", switches._RESTING)]
)
def test_a_stop_on_paper_whose_session_does_not_open_names_alpacas_console(
    name: str, step: str, monkeypatch
) -> None:
    """Paper builds Alpaca's adapter (#153), so its unopened stop keeps the console step."""
    monkeypatch.setattr(switches, "_NO_BROKER", REAL_NO_BROKER)
    assert unopened_stop(name, "paper1") == (
        f"ithildin: not reached: {UNOPENED}. Nothing was written, so {WHAT[name]}. "
        f"Meanwhile, {step}\n"
    )


def test_a_refused_pull_on_paper_names_the_hand_written_switch_before_the_console() -> None:
    """Cancelling at the console stops no new order, so the switch written by hand comes first."""
    line = switches._console(PAPER, stands=False)
    # The runbook's first rule never writes over a standing switch, and the console follows always.
    assert line.startswith(
        "where no kill switch stands at accounts/paper1/switch.json, or whether one does cannot be "
        "told, write the kill switch blob by hand under the owner's role, the one person's "
        "credential paper's bucket admits, as the two rules docs/what-a-person-runs.md gives under "
        "`ithildin switch pull`"
    )
    assert line.index("docs/what-a-person-runs.md") < line.index(switches._CONSOLE)
    assert line.endswith(
        f". Then, whether or not the kill switch stands, {switches._CONSOLE}, and tell the owner "
        "what was written, or, where a kill switch stood and nothing was written, that this stop "
        "holds no entry in it, so a clear of the entries that stand ends this stop too"
    )
    assert switches._console(PAPER, stands=True) == switches._CONSOLE


@pytest.mark.parametrize(
    "argv",
    [
        ["switch", "clear", "--account", NAME, "--name", "a", "--reason", "x"],
        ["strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "x"],
        ["halt", "clear", "--account", NAME, "execution-book_differs-20261201T194000Z-1"]
        + ["--reason", "x"],
        ["stop", "clear", "--account", NAME, "--fired", "2", "--reason", "x"],
    ],
)
def test_a_command_that_is_no_stop_keeps_the_sessions_line_alone(argv: list[str]) -> None:
    out, err = io.StringIO(), io.StringIO()
    assert ithildin.main(argv, tools=unopened_tools, out=out, err=err) == ithildin.UNREACHABLE
    assert err.getvalue() == f"ithildin: not reached: {UNOPENED}\n"


class Reread(Memory):
    """A store whose next delete gets no answer, then whose read fails or finds another pull."""

    then: str | None = None
    unread: str | None = None

    def delete_if_match(self, key, etag):
        then, self.then = self.then, None
        if then is None:
            return super().delete_if_match(key, etag)
        if then == "unread":
            self.unread = key
        else:
            # The delete landed, then another cause's pull created the switch again.
            super().delete_if_match(key, etag)
            self.blobs[key] = body_bytes(
                NAME, {"other": SwitchEntry((SwitchPull("x", NOW, "cd" * 16),))}
            )
        raise StoreUnavailable(key, "503 Slow Down")

    def head(self, key):
        if key == self.unread:
            raise StoreUnavailable(key, "503 SlowDown")
        return super().head(key)


def test_a_clear_whose_write_and_reread_get_no_answer_never_says_it_deleted() -> None:
    """Kills the mutant that reads a failed re-read as a landed delete, and the one that drops
    the branch that reads a later version without the ended name as the write landing."""
    store = Reread(ready().blobs)
    pulled(store)
    store.then = "unread"
    code, out, err = clear(store)
    assert code == ithildin.UNREACHABLE and SWITCH in store.blobs
    assert "and reading it again got no answer" in err and "ithildin status --account" in err
    assert "deleted " not in out + err
    store = Reread(ready().blobs)
    pulled(store)
    store.then = "landed"
    code, out, err = clear(store)
    assert (code, err) == (ithildin.DONE, "")
    assert "the clear's delete of accounts/shadow1/switch.json landed" in out
    assert set(body(store)) == {"other"}


# Each clear on paper, whose bucket holds a promotion record and no deploy record


PAPER1 = "paper1"


def _halt(store: Memory) -> tuple[str, ...]:
    put(store, f"accounts/{PAPER1}/halts/{HALT}.json", b'{"halt":{"unstored":[]}}')
    return ("halt", "clear", "--account", PAPER1, HALT, "--reason", "looked")


def _stop(store: Memory) -> tuple[str, ...]:
    fired(store, name=PAPER1)
    return ("stop", "clear", "--account", PAPER1, "--fired", "2", "--reason", "confirmed")


def _switch(store: Memory) -> tuple[str, ...]:
    pull = ("switch", "pull", "--account", PAPER1, "--name", "drill-a", "--reason", "drill")
    code, _, err = run(store, *pull, hub=Hub(holds={COMMIT: False, PROMOTED: True}))
    # The `no_wait` fixture runs paper as if it built no broker, so the pull owes no wait.
    assert (code, err) == (ithildin.DONE, "")
    assert type(persons(store, PAPER1)[-1]) is SwitchPullNamedEntry
    return ("switch", "clear", "--account", PAPER1, "--name", "drill-a", "--reason", "over")


def _on(store: Memory) -> tuple[str, ...]:
    off = ("strategy", "off", "--account", PAPER1, "--strategy", CHAN)
    code, _, err = run(store, *off, hub=Hub(holds={COMMIT: False, PROMOTED: True}))
    assert (code, err) == (ithildin.DONE, "")
    assert type(persons(store, PAPER1)[-1]) is StrategyOffEntry
    return ("strategy", "on", "--account", PAPER1, "--strategy", CHAN, "--reason", "checked")


@pytest.mark.parametrize(
    ("stand", "cleared"),
    [
        (_halt, "ClearEntry"),
        (_stop, "StopClearedEntry"),
        (_switch, "SwitchClearNamedEntry"),
        (_on, "StrategyOnEntry"),
    ],
)
def test_each_clear_on_paper_reads_the_promotion_records_commit_and_journals(
    stand, cleared: str
) -> None:
    store = Memory()
    promoted(store)
    put(store, f"accounts/{PAPER1}/caps.json", caps(name=PAPER1))
    if stand is not _stop:
        journal = Journal(store, PAPER1, WRITER)
        journal.record(journal.view(), opening(account=PAPER1), NOW)
    argv = stand(store)
    before = len(persons(store, PAPER1))
    hub = Hub(holds={COMMIT: False, PROMOTED: True})
    code, out, err = run(store, *argv, hub=hub)
    assert (code, err) == (ithildin.DONE, ""), out
    assert not [k for k in store.blobs if k.startswith("release/deploys/")]
    assert "compare 1111" in hub.asked
    made = persons(store, PAPER1)
    assert len(made) == before + 1 and type(made[-1]).__name__ == cleared
