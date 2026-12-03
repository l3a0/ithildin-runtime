"""The replay that runs a shadow decision's stages again on its recorded inputs (#390).

`runtime/replay.py` says what the replay reads and runs, and
`monitoring/replay.py` what the comparison reads and when a difference is
explained. Most tests here run test 1's handlers decision by decision through
`tests/support/replaying.py`, which writes the files shadow writes, and then
run the comparison's stage on each, so the replay is tested on real stage
output. Each test runs its own decisions in a folder of its own, since a
record one test journals would change every later decision of another.

A difference is made by handing the comparison a replayer that changes one
input on its way in, such as a strategy switched off in the replay alone, so
the run itself stays as shadow ran it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    InstrumentId,
    KeyExists,
    OrderIntent,
    OrderType,
    StoreUnavailable,
    TimeInForce,
    caps_key,
    encode,
    release_key,
    sha256_of,
)
from ithildinruntime.journal import (
    ClearEntry,
    HoldEntry,
    Journal,
    Record,
    SwitchPullEntry,
    record_of,
)
from ithildinruntime.monitoring import (
    ORDER_FIELDS,
    REPLAY_DIFFERS,
    REPLAY_UNCOMPARED,
    Compared,
    DecisionCompared,
    Replayed,
    ReplayInputs,
    ReplayResult,
)
from ithildinruntime.monitoring.replay import _orders_differ
from tests.support.journals import BY
from tests.support.order_world import caps_blob
from tests.support.replaying import Replaying
from tests.support.trading import ACCOUNT, STRATEGY, caps_on

NAME = STRATEGY.name
# The writer of the records a test journals on shadow's account, as a person's command would.
WRITER = "e" * 32


class Changed:
    """A replayer that hands the real one changed inputs, or a judge that also looks."""

    def __init__(
        self,
        replayer: Callable,
        change: Callable[[ReplayInputs], ReplayInputs] = lambda inputs: inputs,
        look: Callable[[ReplayInputs, Replayed], None] = lambda inputs, made: None,
    ) -> None:
        self._replayer = replayer
        self._change = change
        self._look = look
        self.seen: list[ReplayInputs] = []

    def __call__(self, inputs, report, judge):
        changed = self._change(inputs)
        self.seen.append(changed)

        def looked(made: Replayed) -> DecisionCompared:
            self._look(changed, made)
            return judge(made)

        return self._replayer(changed, report, looked)


def off_in_the_replay(inputs: ReplayInputs) -> ReplayInputs:
    """The strategy switched off in the replay alone, so it plans no order shadow planned."""
    return replace(inputs, off=(NAME,))


def journaled(made: Replaying, record: Record, at: datetime) -> int:
    """Journal `record` on shadow's account at `at`, and give its entry's number."""
    journal = Journal(made.made.store, ACCOUNT, WRITER)
    ack, _ = journal.record(journal.view(), record, at)
    return ack.seq


def only(result: ReplayResult) -> DecisionCompared:
    (one,) = result.decisions
    return one


def pages(made: Replaying) -> list[str]:
    return [a.row for a in made.channel.alarms]


@pytest.fixture
def made(every_session, tmp_path: Path) -> Replaying:
    return Replaying(every_session, tmp_path)


# Test 1 and 2: a run of every handler, replayed, matches


def test_2_each_decision_of_a_run_matches_its_replay(made: Replaying) -> None:
    days, first = made.made.days, made.made.first
    sent = made.decide(0)
    sent_result = made.compare(sent)
    # The next decision's recover reads the first one's fills from its stored capture.
    filled = made.decide(1)
    filled_result = made.compare(filled)
    # The gate refuses the third decision's first order, past an open-order limit of none.
    refusing = replace(caps_on(days[first + 2]), max_open_orders=0)
    refused = made.decide(2, refusing)
    refused_result = made.compare(refused)
    for result in (sent_result, filled_result, refused_result):
        assert only(result).end is Compared.MATCHED, only(result).why
        assert result.matched and result.replayed == 1
    assert "same 2 orders" in only(sent_result).why
    records = [record_of(e) for e in Journal(made.made.store, ACCOUNT).read()]
    verdicts = {
        r.client_order_id: r.verdict.approved for r in records if type(r).__name__ == "VerdictEntry"
    }
    assert False in verdicts.values() and True in verdicts.values()
    assert pages(made) == []


def test_1_the_replay_plans_the_orders_shadow_journaled_on_all_six_fields(made: Replaying) -> None:
    looked: list[tuple[tuple, tuple]] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        ours = _decided(Journal(made.made.store, ACCOUNT), inputs.decision_at)
        theirs = _decided(Journal(replayed.store, ACCOUNT), inputs.decision_at)
        looked.append((ours, theirs))

    at = made.decide(0)
    assert only(made.compare(at, Changed(made.replayer, look=look))).end is Compared.MATCHED
    ((ours, theirs),) = looked
    assert len(ours) == 2 and ours == theirs


def _decided(journal: Journal, at: datetime) -> tuple[OrderIntent, ...]:
    found = [record_of(e) for e in journal.read()]
    (planned,) = [r for r in found if type(r).__name__ == "DecisionEntry" and r.decision_at == at]
    return planned.orders


def _intent(**changes: object) -> OrderIntent:
    fields: dict[str, object] = {
        "client_order_id": "ith-chan_bollinger-20260101T200000Z-01",
        "strategy": NAME,
        "instrument": InstrumentId("GLD"),
        "qty": Decimal(5),
        "type": OrderType.MARKET,
        "time_in_force": TimeInForce.CLS,
    }
    return OrderIntent(**fields | changes)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client_order_id", "ith-chan_bollinger-20260101T200000Z-02"),
        ("strategy", "another"),
        ("instrument", InstrumentId("USO")),
        ("qty", Decimal(-5)),
        ("type", OrderType.MARKET_ON_CLOSE),
        ("time_in_force", TimeInForce.DAY),
    ],
)
def test_1_each_of_the_six_fields_is_compared(field: str, value: object) -> None:
    assert field in ORDER_FIELDS and len(ORDER_FIELDS) == 6
    ours, theirs = _intent(), _intent(**{field: value})
    said = _orders_differ((ours,), (theirs,))
    assert said is not None and f"in its {field}" in said
    assert _orders_differ((ours,), (ours,)) is None


def test_1_an_order_only_one_side_planned_is_a_difference() -> None:
    said = _orders_differ((_intent(),), ())
    assert said is not None and "shadow planned 1 orders and the replay 0" in said


# Test 3: what explains a difference


def test_3_a_switch_pull_standing_at_the_decision_explains_a_difference(made: Replaying) -> None:
    at = made.decide(0)
    seq = journaled(made, SwitchPullEntry('"p"', at, "a drill", BY), at)
    result = made.compare(at, Changed(made.replayer, off_in_the_replay))
    one = only(result)
    assert one.end is Compared.EXPLAINED, one.why
    assert f"the kill switch pulled at entry {seq}" in one.why
    assert "shadow planned 2 orders and the replay 0" in one.why
    assert result.matched and pages(made) == []


def test_3_a_hold_standing_at_the_decision_explains_a_difference(made: Replaying) -> None:
    at = made.decide(0)
    firing = f"execution-book_differs-{at:%Y%m%dT%H%M%SZ}-1"
    seq = journaled(made, HoldEntry(firing, "the book and the broker differ"), at)
    one = only(made.compare(at, Changed(made.replayer, off_in_the_replay)))
    assert one.end is Compared.EXPLAINED and f"the hold at entry {seq}" in one.why


def test_3_a_hold_cleared_before_the_decision_explains_nothing_and_pages_once(
    made: Replaying,
) -> None:
    at = made.decide(0)
    firing = f"execution-book_differs-{at:%Y%m%dT%H%M%SZ}-1"
    journaled(made, HoldEntry(firing, "the book and the broker differ"), at)
    journaled(made, ClearEntry(firing, None, "put right at the broker", BY), at)
    result = made.compare(at, Changed(made.replayer, off_in_the_replay))
    one = only(result)
    assert one.end is Compared.DIFFERS and not result.matched
    assert one.why.startswith("shadow planned 2 orders and the replay 0")
    assert pages(made) == [REPLAY_DIFFERS.row]
    reason = made.channel.alarms[0].reason
    assert f"{at:%Y-%m-%dT%H:%M}Z" in reason and "replay.json" in reason
    assert "promotion counts none" in reason
    # The comparison's result stands, so a second run pages nothing more.
    made.compare(at, Changed(made.replayer, off_in_the_replay))
    assert pages(made) == [REPLAY_DIFFERS.row]


def test_3_a_record_journaled_past_the_session_close_explains_nothing(made: Replaying) -> None:
    from ithildinruntime.core import load_sessions

    at = made.decide(0)
    later = load_sessions().opened_by(at).close.replace(microsecond=1)
    journaled(made, SwitchPullEntry('"p"', later, "after the close", BY), later)
    one = only(made.compare(at, Changed(made.replayer, off_in_the_replay)))
    assert one.end is Compared.DIFFERS, one.why


# Test 4: an input the replay cannot read, and a stage that halts on one side alone


def test_4_a_broker_call_with_no_stored_answer_is_not_compared(made: Replaying) -> None:
    at = made.decide(0)
    result = made.compare(at, Changed(made.replayer, lambda i: replace(i, captures=())))
    one = only(result)
    assert one.end is Compared.UNCOMPARED
    assert "no answer at this decision to the broker's calls: a read of" in one.why
    assert not result.matched and pages(made) == [REPLAY_UNCOMPARED.row]


def test_4_a_replayed_stage_that_halts_where_shadows_did_not_differs(made: Replaying) -> None:
    at = made.decide(0)
    # The replay's stress records hold none, so its risk stage halts where shadow's did not.
    empty = made.folder.parent / "no_stress_moves.toml"
    empty.write_text("")
    replayer = _replayer(made, stress_moves=empty)
    one = only(made.compare(at, replayer))
    assert one.end is Compared.DIFFERS, one.why
    assert one.why.startswith("risk stored a halt on the replay alone")


def _replayer(made: Replaying, **changes: object):
    from ithildinruntime.runtime.replay import Replayer
    from tests.support.trading import DEPLOYMENT, RELEASE, RUN, TABLE

    fields: dict[str, object] = {
        "source": made.made.store,
        "storage": made.made.storage,
        "root": made.folder,
        "account": ACCOUNT,
        "deployment": DEPLOYMENT,
        "run": RUN,
        "release": RELEASE,
        "table": TABLE,
        "stress_moves": made.made.records,
        "timer": made.timer,
    }
    return Replayer(**fields | changes)  # type: ignore[arg-type]


# Test 5: each decision starts from shadow's journal at its own time


def test_5_two_decisions_in_a_row_each_start_from_shadows_journal(made: Replaying) -> None:
    acks: list[list[str]] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        records = [record_of(e) for e in Journal(replayed.store, ACCOUNT).read()]
        acks.append([r.broker_order_id for r in records if type(r).__name__ == "AckEntry"])

    spy = Changed(made.replayer, look=look)
    first = made.decide(0)
    assert only(made.compare(first, spy)).end is Compared.MATCHED
    second = made.decide(1)
    assert only(made.compare(second, spy)).end is Compared.MATCHED
    one, two = spy.seen
    assert all(e.built_at < first for e in one.journal)
    assert all(e.built_at < second for e in two.journal)
    assert max(e.built_at for e in two.journal) == first
    # The second replay's journal holds shadow's acknowledgements of the first decision and the
    # replay's own of the second, and none the first replay wrote.
    # Each replay's journal holds its own two acknowledgements alone, beside shadow's of the
    # decisions before it, so the first replay's never reach the second.
    assert [a.startswith("replay-o-") for a in acks[0]] == [True, True]
    assert sum(a.startswith("replay-o-") for a in acks[1]) == 2
    assert sum(a.startswith("sim-") for a in acks[1]) == 2


# Test 6: the account's own blobs


def test_6_a_strategy_off_on_shadow_is_off_in_the_replay(made: Replaying) -> None:
    from ithildinruntime.core import off_switch_key

    off = encode({"reason": "a drill"})
    made.made.store.create(off_switch_key(ACCOUNT, NAME), off, sha256_of(off))
    at = made.decide(0)
    spy = Changed(made.replayer)
    one = only(made.compare(at, spy))
    assert spy.seen[0].off == (NAME,)
    assert one.end is Compared.MATCHED and "no orders" in one.why


def test_6_caps_rewritten_since_the_verdicts_are_not_compared(made: Replaying) -> None:
    days, first = made.made.days, made.made.first
    at = made.decide(0)
    store, key = made.made.store, caps_key(ACCOUNT)
    blob = caps_blob(replace(caps_on(days[first]), max_open_orders=99), ACCOUNT)
    store.replace_if_match(key, blob, sha256_of(blob), store.head(key).etag)
    one = only(made.compare(at))
    assert one.end is Compared.UNCOMPARED and "rewrote the caps since" in one.why


def test_6_each_release_blob_a_clear_names_is_copied(made: Replaying) -> None:
    at = made.decide(0)
    body = encode({"release": "the owner's"})
    sha = sha256_of(body)
    made.made.store.create(release_key(ACCOUNT, sha), body, sha)
    copied: list[bytes] = []

    def with_clear(inputs: ReplayInputs) -> ReplayInputs:
        return replace(inputs, releases=(sha,))

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        copied.append(replayed.store.get(release_key(ACCOUNT, sha)))

    made.compare(at, Changed(made.replayer, with_clear, look))
    assert copied == [body]


def test_6_a_decision_after_shadows_first_send_takes_the_free_lease_and_sends(
    made: Replaying,
) -> None:
    acks: list[str] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        records = [record_of(e) for e in Journal(replayed.store, ACCOUNT).read()]
        assert any(type(r).__name__ == "SendingEntry" for r in records[: len(inputs.journal)])
        acks.extend(r.broker_order_id for r in records if type(r).__name__ == "AckEntry")

    made.decide(0)
    at = made.decide(1)
    assert only(made.compare(at, Changed(made.replayer, look=look))).end is Compared.MATCHED
    assert sum(a.startswith("replay-o-") for a in acks) == 2


# Test 7 and 8: the replay's own folder


def test_7_a_folder_past_its_size_is_not_compared_and_removed(every_session, tmp_path) -> None:
    made = Replaying(every_session, tmp_path, limit=1_000)
    at = made.decide(0)
    one = only(made.compare(at))
    assert one.end is Compared.UNCOMPARED and "passed its 1000 bytes" in one.why
    assert list(made.folder.iterdir()) == []


def test_7_the_folder_is_gone_after_a_replay_that_matched(made: Replaying) -> None:
    at = made.decide(0)
    assert only(made.compare(at)).end is Compared.MATCHED
    assert list(made.folder.iterdir()) == []


class _Refusing:
    """Shadow's store, which refuses every write, as the replay must never write to it."""

    def __init__(self, store) -> None:
        self._store = store
        self.writes = 0

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def create(self, key: str, data: bytes, sha256: str) -> str:
        self.writes += 1
        raise StoreUnavailable("shadow's store takes no write from the replay")

    def replace_if_match(self, key: str, data: bytes, sha256: str, etag: str) -> str:
        self.writes += 1
        raise StoreUnavailable("shadow's store takes no write from the replay")


def test_8_the_replay_writes_nothing_outside_its_folder(made: Replaying) -> None:
    at = made.decide(0)
    refusing = _Refusing(made.made.store)
    assert only(made.compare(at, _replayer(made, source=refusing))).end is Compared.MATCHED
    assert refusing.writes == 0


def test_8_a_second_attempt_starts_from_an_empty_folder(made: Replaying) -> None:
    at = made.decide(0)
    left = made.folder / "replay-left" / "journal"
    left.mkdir(parents=True)
    (left / "x.json").write_text("{}")
    folders: list[list[str]] = []

    def look(inputs: ReplayInputs, replayed: Replayed) -> None:
        folders.append(sorted(p.name for p in made.folder.iterdir()))
        # The replay's own store refuses a key it already holds, so nothing was there before.
        with pytest.raises(KeyExists):
            data = encode(inputs.journal[0])
            replayed.store.create(
                f"journal/{ACCOUNT}/{inputs.journal[0].seq:012d}.json", data, sha256_of(data)
            )

    spy = Changed(made.replayer, look=look)
    made.compare(at, spy)
    made.replayer(spy.seen[0], lambda: None, lambda replayed: look(spy.seen[0], replayed))
    assert len(folders) == 2
    assert all(len(names) == 1 and names[0] != "replay-left" for names in folders)
    assert folders[0] != folders[1]
    assert list(made.folder.iterdir()) == []
