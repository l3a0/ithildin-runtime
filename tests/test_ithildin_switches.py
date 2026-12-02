"""`ithildin switch pull|clear` and `ithildin strategy off|on`, against a store in memory.

The two stops write their blob before the release check, so a check that
refuses leaves the stop standing and unjournaled. The two releases check first
and write nothing it refuses. Each delete carries the tag the run read, so a
write that lands after the read survives it.
"""

from __future__ import annotations

import io
import json
from datetime import timedelta

from ithildinruntime.core import (
    BlobMissing,
    Mode,
    StoredBlob,
    StoreUnavailable,
    kill_switch_key,
    off_switch_key,
    strategy_halt_key,
)
from ithildinruntime.core.accounts import Account
from ithildinruntime.journal import (
    IntentEntry,
    Journal,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchClearEntry,
    SwitchDoneEntry,
    SwitchPullEntry,
)
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.release_check import Unreachable
from ithildinruntime.runtime.ithildin.switches import STOP_REASON
from tests.support.journals import AT, BY, Memory, add, decision, opening, planned, read
from tests.test_ithildin import COMMIT, NAME, NOW, WHO, WRITER, Hub, caps, put, released

SWITCH = kill_switch_key(NAME)
CHAN = "chan_bollinger"
OFF = off_switch_key(NAME, CHAN)
PAPER = Account("paper1", "paper", Mode.PAPER, "paper", "us-east-1", "b", (CHAN,))


def ready(name: str = NAME) -> Memory:
    """A store whose releases read every kind, and whose journal holds its opening."""
    store = Memory()
    released(store)
    put(store, f"accounts/{name}/caps.json", caps())
    journal = Journal(store, name, WRITER)
    journal.record(journal.view(), opening(account=name), NOW)
    return store


def run(store, *argv: str, hub: Hub | None = None):
    """Run one command on shadow1, where no wait is owed, since shadow builds no broker."""
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, hub or Hub(), lambda: NOW, writer=WRITER, sleep=_no_sleep)
    code = ithildin.main(list(argv), tools=lambda _: made, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _no_sleep(seconds: float) -> None:
    raise AssertionError(f"slept {seconds} seconds where no wait was owed")


def persons(store, name: str = NAME) -> list:
    return list(Journal(store, name).view().persons.values())


# switch pull


def test_a_pull_writes_the_switch_journals_it_with_the_default_reason_and_says_no_broker() -> None:
    store = ready()
    code, out, err = run(store, "switch", "pull", "--account", NAME)
    assert (code, err) == (ithildin.DONE, "")
    stored = store.head(SWITCH)
    assert persons(store) == [SwitchPullEntry(stored.etag, stored.stored_at, STOP_REASON, BY)]
    assert json.loads(store.blobs[SWITCH])["by"] == BY
    assert f"entry 2 journals the pull, by {WHO}" in out
    assert "shadow builds no broker yet, so no order rests there" in out


def test_a_second_pull_writes_a_new_version_and_journals_a_pull_of_its_own() -> None:
    store = ready()
    run(store, "switch", "pull", "--account", NAME, "--reason", "first")
    first = store.head(SWITCH).etag
    code, out, _ = run(store, "switch", "pull", "--account", NAME, "--reason", "first")
    assert code == ithildin.DONE and "beside a pull already set" in out
    pulls = persons(store)
    assert [p.reason for p in pulls] == ["first", "first"]
    assert pulls[0].switch == first != pulls[1].switch == store.head(SWITCH).etag


def test_a_pull_the_release_check_refuses_stands_unjournaled() -> None:
    store = ready()
    code, out, err = run(store, "switch", "pull", "--account", NAME, hub=Hub(holds={COMMIT: False}))
    assert code == ithildin.REFUSED and SWITCH in store.blobs and persons(store) == []
    assert "the kill switch of shadow1 is pulled" in out
    assert "the kill switch is pulled and stays pulled, but it is not journaled" in err
    assert "does not read switch_pull" in err


class Silent(Hub):
    def merge_commit(self, pull_request: int) -> str | None:
        raise Unreachable("GitHub did not answer")


def test_a_pull_while_github_does_not_answer_still_pulls_the_switch() -> None:
    store = ready()
    code, _, err = run(store, "switch", "pull", "--account", NAME, hub=Silent())
    assert code == ithildin.UNREACHABLE and SWITCH in store.blobs and persons(store) == []
    assert "stays pulled, but it is not journaled: GitHub did not answer" in err


class Replaced(Memory):
    """A store where another pull replaces the switch right after this run's write."""

    def create(self, key, data, sha256):
        tag = super().create(key, data, sha256)
        if key == SWITCH:
            self.blobs[key] = b'{"later":true}'
        return tag


def test_a_pull_a_later_pull_replaced_before_its_read_journals_nothing() -> None:
    store = Replaced(ready().blobs)
    code, out, _ = run(store, "switch", "pull", "--account", NAME)
    assert code == ithildin.DONE and persons(store) == []
    assert "a later pull replaced this run's version" in out


def test_a_pull_on_an_account_with_a_broker_reads_the_journal_once_at_the_deadline() -> None:
    store = ready(PAPER.name)
    slept: list[float] = []

    def served(seconds: float) -> None:
        slept.append(seconds)
        journal = Journal(store, PAPER.name, WRITER)
        add(journal, read())
        pull = store.head(kill_switch_key(PAPER.name))
        add(journal, SwitchDoneEntry(pull.etag, pull.stored_at, journal.head().seq))

    code, out = run_on(store, served, now=AT)
    # The pull's stored time is AT, so its deadline is two minutes on, before the cutoff.
    assert code == ithildin.DONE and slept == [120.0]
    assert "entry 4 says execution's cancels for this pull are done" in out


def run_on(store, sleep, now):
    out, err = io.StringIO(), io.StringIO()
    tools = Tools(store, lambda: BY, Hub(), lambda: now, writer=WRITER, sleep=sleep)
    code = _main_on(PAPER, ["switch", "pull", "--account", PAPER.name], tools, out, err)
    return code, out.getvalue() + err.getvalue()


def _main_on(place, argv, made, out, err):
    import ithildinruntime.runtime.ithildin as tool

    real = tool.account
    tool.account = lambda _: place
    try:
        return tool.main(argv, tools=lambda _: made, out=out, err=err)
    finally:
        tool.account = real


def test_a_pull_no_entry_serves_by_the_deadline_names_the_console() -> None:
    store = ready(PAPER.name)
    slept: list[float] = []
    code, out = run_on(store, slept.append, now=AT + timedelta(seconds=30))
    assert code == ithildin.DONE and slept == [90.0]
    assert "no entry says this pull's cancels are done" in out
    assert "cancel each order still open at the broker's own console" in out


def test_a_pull_past_the_deadline_names_the_console_at_once() -> None:
    store = ready(PAPER.name)
    code, out = run_on(store, _no_sleep, now=AT + timedelta(minutes=2))
    assert code == ithildin.DONE
    assert "past the last session's cancel cutoff, so cancel each order" in out


# switch clear


def pulled(store: Memory) -> StoredBlob:
    run(store, "switch", "pull", "--account", NAME)
    return store.head(SWITCH)


def test_a_switch_clear_journals_the_clear_of_the_pull_then_deletes_it() -> None:
    store = ready()
    pull = pulled(store)
    code, out, err = run(store, "switch", "clear", "--account", NAME, "--reason", "drill over")
    assert (code, err) == (ithildin.DONE, "")
    assert persons(store)[-1] == SwitchClearEntry(pull.etag, pull.stored_at, "drill over", BY)
    assert SWITCH not in store.blobs and f"deleted the kill switch at {SWITCH}" in out
    assert "shadow builds no broker yet" in out
    code, out, _ = run(store, "switch", "clear", "--account", NAME, "--reason", "again")
    assert code == ithildin.DONE
    assert f"is not pulled, and entry 3 cleared the last, by {WHO}" in out
    assert len(persons(store)) == 2


def test_a_switch_clear_needs_a_reason() -> None:
    code, _, err = run(ready(), "switch", "clear", "--account", NAME)
    assert code == ithildin.USAGE and "--reason" in err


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


def test_a_switch_clear_that_died_before_its_delete_only_deletes_on_the_rerun() -> None:
    store = NoDelete(ready().blobs)
    pulled(store)
    code, _, err = run(store, "switch", "clear", "--account", NAME, "--reason", "r")
    assert code == ithildin.UNREACHABLE and "may not have been deleted" in err
    store.answer = None
    code, out, _ = run(store, "switch", "clear", "--account", NAME, "--reason", "r")
    assert code == ithildin.DONE and "already journals the clear" in out
    assert SWITCH not in store.blobs
    assert [type(p) for p in persons(store)] == [SwitchPullEntry, SwitchClearEntry]


def test_a_pull_that_lands_after_the_clears_read_keeps_the_switch_set() -> None:
    store = NoDelete(ready().blobs)
    store.answer = None
    pulled(store)
    store.later = b'{"later":true}'
    code, _, err = run(store, "switch", "clear", "--account", NAME, "--reason", "r")
    assert code == ithildin.REFUSED and store.blobs[SWITCH] == b'{"later":true}'
    assert "a pull landed after this run's read, so the switch stays pulled" in err


def test_a_refused_switch_delete_names_who_may() -> None:
    store = NoDelete(ready().blobs)
    store.answer = "403 AccessDenied"
    pulled(store)
    code, _, err = run(store, "switch", "clear", "--account", NAME, "--reason", "r")
    assert code == ithildin.REFUSED and SWITCH in store.blobs
    assert "the release is journaled, but the kill switch" in err and "switch_clearer_arns" in err


def test_a_switch_clear_the_release_check_refuses_writes_nothing() -> None:
    store = ready()
    pulled(store)
    hub = Hub(holds={COMMIT: False})
    code, _, err = run(store, "switch", "clear", "--account", NAME, "--reason", "r", hub=hub)
    assert code == ithildin.REFUSED and "does not read switch_clear" in err
    assert SWITCH in store.blobs and [type(p) for p in persons(store)] == [SwitchPullEntry]


def test_a_switch_written_by_hand_is_cleared_by_its_version() -> None:
    store = ready()
    put(store, SWITCH, b"")
    pull = store.head(SWITCH)
    code, _, _ = run(store, "switch", "clear", "--account", NAME, "--reason", "r")
    assert code == ithildin.DONE and SWITCH not in store.blobs
    assert persons(store) == [SwitchClearEntry(pull.etag, pull.stored_at, "r", BY)]


# strategy off


def test_a_strategy_off_creates_its_switch_journals_it_and_lists_its_orders() -> None:
    store = ready()
    journal = Journal(store, NAME, WRITER)
    order = planned(1, 1)
    for record in (read(), decision(order), IntentEntry(3, order)):
        add(journal, record)
    code, out, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert (code, err) == (ithildin.DONE, "")
    stored = store.head(OFF)
    assert persons(store) == [
        StrategyOffEntry(CHAN, stored.etag, stored.stored_at, STOP_REASON, BY)
    ]
    assert json.loads(store.blobs[OFF])["strategy"] == CHAN
    assert f"{order.client_order_id} (GLD, 1, Intended)" in out and "No sort runs yet" in out


def test_a_second_strategy_off_journals_nothing_more() -> None:
    store = ready()
    run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    code, out, _ = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert code == ithildin.DONE and "was already off" in out
    assert "nothing more to do: entry 2 journals this switch-off" in out
    assert len(persons(store)) == 1


def test_a_strategy_off_after_a_run_that_died_journals_the_version_that_stands() -> None:
    store = ready()
    put(store, OFF, b"{}")
    stored = store.head(OFF)
    code, out, _ = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN)
    assert code == ithildin.DONE and "was already off" in out
    assert persons(store) == [
        StrategyOffEntry(CHAN, stored.etag, stored.stored_at, STOP_REASON, BY)
    ]


def test_a_strategy_off_the_release_check_refuses_stays_off_unjournaled() -> None:
    store = ready()
    hub = Hub(holds={COMMIT: False})
    code, _, err = run(store, "strategy", "off", "--account", NAME, "--strategy", CHAN, hub=hub)
    assert code == ithildin.REFUSED and OFF in store.blobs and persons(store) == []
    assert f"{CHAN} is off and stays off, but it is not journaled" in err


def test_a_strategy_the_table_does_not_name_is_refused_before_any_write() -> None:
    store = ready()
    for command in ("off", "on"):
        code, _, err = run(
            store, "strategy", command, "--account", NAME, "--strategy", "other", "--reason", "r"
        )
        assert code == ithildin.REFUSED and "trades no strategy 'other'" in err
    assert off_switch_key(NAME, "other") not in store.blobs and persons(store) == []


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
    assert OFF not in store.blobs and "not checked: whether the strategy is retired" in out
    code, out, _ = run(
        store, "strategy", "on", "--account", NAME, "--strategy", CHAN, "--reason", "again"
    )
    assert code == ithildin.DONE and f"is not off on {NAME}, and entry 3 switched it on" in out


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


def test_a_stop_blob_the_store_cannot_read_back_says_the_stop_stands() -> None:
    class Blind(Memory):
        def head(self, key):
            if key == SWITCH and key in self.blobs:
                raise StoreUnavailable(key, "503 Slow Down")
            if key not in self.blobs:
                raise BlobMissing(key, "no blob")
            return super().head(key)

    store = Blind(ready().blobs)
    code, _, err = run(store, "switch", "pull", "--account", NAME)
    assert code == ithildin.UNREACHABLE and SWITCH in store.blobs and persons(store) == []
    assert "the switch is pulled, but" in err and "could not be read back" in err
