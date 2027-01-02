"""The overnight replay of an open sample's sessions under paper's newest release (#918).

`tests/support/sampling.py` runs sessions of `chan_bollinger` through every stage, each on the
release a test names, and stores what paper stores. The job under test is the one the host's
container runs, `runtime.release_replay.run`, over that store. A release that changes nothing
is another digest over the same strategy file, and one that changes an order is one whose
file, or whose code, a test changed. Each heading names the issue's own test by its number.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    LONGEST_SPAN,
    MOST_TRADES,
    RECOVER_STAGE,
    REGISTERED_SIZE,
    RISK_STAGE,
    SEND_STAGE,
    VERDICT_ENDS,
    DecisionReplay,
    DecisionReplayed,
    ExchangeTime,
    Halt,
    HardCaps,
    InstrumentId,
    OrderIntent,
    OrderType,
    ReleaseDiffers,
    ReplaysSettled,
    Retry,
    SessionReplayed,
    Snapshot,
    Storage,
    TimeInForce,
    decode,
    load_sessions,
    order_id,
    output_key,
    release_differs_key,
    replay_settled_key,
    result_key,
    session_replayed_key,
    session_unread_key,
    sha256_of,
    what_ran,
)
from ithildinruntime.monitoring import (
    RELEASE_DIFFERS,
    RELEASE_REPLAY_TIME,
    RELEASE_UNREAD,
    Emitted,
    EmittedOrders,
)
from ithildinruntime.monitoring import release_replay as job
from ithildinruntime.runtime import release_replay, units
from ithildinruntime.runtime.deployment import (
    RELEASE_REPLAY_EVERY,
    RELEASE_REPLAY_FIRST,
    RELEASE_REPLAY_GRACE,
    RELEASE_REPLAY_LAST,
    RELEASE_REPLAY_SLICE,
    RELEASE_REPLAY_STOP,
    SESSION_STOP,
    SESSION_TIMER,
)
from ithildinruntime.runtime.supervisor import retiring
from tests.support import trading
from tests.support.bundles import answer, made
from tests.support.sampling import SAMPLE, A, B, C, Clock, Sampled, at_night
from tests.test_account_check import PINS
from tests.test_account_check import read as settings


@pytest.fixture
def sampled(every_session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sampled:  # noqa: ANN001
    return _sampled(every_session, tmp_path, monkeypatch)


def _sampled(every_session, tmp_path, monkeypatch, **named) -> Sampled:  # noqa: ANN001, ANN003
    from tests.test_replay import _caps_of

    _caps_of(monkeypatch, {"broker_account": PINS})
    monkeypatch.setattr(
        "ithildinruntime.execution.brokers.simulated.SimulatedBroker.settings",
        lambda self, cash, whitelist=True: settings(),
    )
    return Sampled(every_session, tmp_path, monkeypatch, **named)


def _key(sampled: Sampled, make: Callable[..., str], *named: object) -> str:
    return make(trading.DEPLOYMENT, sampled.days[0].isoformat(), SAMPLE, *named)


def record(sampled: Sampled, n: int = 0, release: str = B) -> SessionReplayed:
    key = _key(sampled, session_replayed_key, release, sampled.days[n])
    return decode(sampled.store.get(key), SessionReplayed)


def settled(sampled: Sampled, n: int = 0, release: str = B) -> ReplaysSettled:
    key = _key(sampled, replay_settled_key, sampled.days[n], release)
    return decode(sampled.store.get(key), ReplaysSettled)


def differs(sampled: Sampled, release: str = B) -> ReleaseDiffers:
    return decode(sampled.store.get(_key(sampled, release_differs_key, release)), ReleaseDiffers)


def changes_an_order(sampled: Sampled) -> None:
    """The next release sizes every order of the strategy smaller, by its own code."""
    from ithildinruntime.monitoring import paper

    real = paper.emitted_by

    def halved(replayed, at):  # noqa: ANN001, ANN202
        return {name: replace(one, qty=one.qty - 1) for name, one in real(replayed, at).items()}

    sampled.patch.setattr(job, "emitted_by", halved)


def causes(sampled: Sampled) -> list[str]:
    for alarm in sampled.channel.alarms:
        assert "ith-" not in alarm.reason, "a page names no order"
    return [alarm.cause.partition(":")[0] for alarm in sampled.channel.alarms]


# 1. Equal orders, one order different, and zero orders compared

_HEAD = "added,id,ticker,first_session,last_session\n"


def test_1_a_release_that_gives_every_recorded_order_settles_the_replay(sampled: Sampled) -> None:
    sampled.session(0)
    sampled.session(1)
    assert sampled.replayed(B) == 0
    one = settled(sampled, 1)
    assert (one.release, one.ran, one.through) == (B, (A,), sampled.days[1])
    assert (one.sessions, one.replayed, one.orders) == (2, 2, 4)
    assert [record(sampled, n).orders for n in (0, 1)] == [2, 2]
    assert causes(sampled) == []


def test_1_a_session_on_a_bundle_is_another_release_than_its_image_alone(sampled: Sampled) -> None:
    """A bundle that moves under one image can change an order as a new image can."""
    ran = what_ran(B, "d" * 64)
    sampled.session(0, release=B, bundle="d" * 64)
    sampled.session(1, release=B)
    assert sampled.replayed(B) == 0
    # The first session ran the bundle, so it runs again, and the second ran what is pinned now.
    assert record(sampled, 0).ran == ran
    one = settled(sampled, 1)
    assert (one.release, one.ran) == (B, (ran,))
    done = (sampled.root / "state" / release_replay.DONE).read_text()
    assert done == f"{sampled.days[1]} {B}\n" and causes(sampled) == []


def test_1_a_release_on_a_bundle_stores_and_says_everything_under_both_names(
    sampled: Sampled, tmp_path: Path
) -> None:
    """The host reads the night as done, and the supervisor the sample as replayed, by that name."""
    runs = answer(made(tmp_path / "bundle"))
    ran = what_ran(B, runs.sha256)
    sampled.session(0)
    assert sampled.replayed(B, bundle=runs) == 0
    assert record(sampled, 0, ran).release == ran
    one = settled(sampled, 0, ran)
    assert (one.release, one.ran) == (ran, (A,))
    done = (sampled.root / "state" / release_replay.DONE).read_text()
    assert done == f"{sampled.days[0]} {ran}\n" and causes(sampled) == []


def test_1_two_bundles_under_one_image_that_change_an_order_page_apart(
    sampled: Sampled, tmp_path: Path
) -> None:
    sampled.session(0)
    changes_an_order(sampled)
    first = answer(made(tmp_path / "first"))
    second = answer(made(tmp_path / "second", **{"reference/security_master.csv": _HEAD}))
    assert first.sha256 != second.sha256
    for runs in (first, second):
        assert sampled.replayed(B, bundle=runs) == 0
        ran = what_ran(B, runs.sha256)
        assert differs(sampled, ran).release == ran
        assert f"the release {B} with bundle {runs.sha256[:12]} changes" in (
            sampled.channel.alarms[-1].reason
        )
    assert len(sampled.channel.alarms) == 2


def test_1_a_page_names_a_bundle_by_the_start_of_its_hash(sampled: Sampled) -> None:
    sampled.session(0, release=A, bundle="d" * 64)
    changes_an_order(sampled)
    assert sampled.replayed(B) == 0
    (page,) = sampled.channel.alarms
    assert f"which ran on {A} with bundle dddddddddddd, in the sample" in page.reason
    assert "d" * 13 not in page.reason
    assert differs(sampled).ran == what_ran(A, "d" * 64)


def test_1_one_order_that_differs_pages_with_the_release_and_the_first_session(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    sampled.session(1)
    changes_an_order(sampled)
    assert sampled.replayed(B) == 0
    one = differs(sampled)
    assert (one.release, one.session, one.ran) == (B, sampled.days[0], A)
    assert causes(sampled) == [RELEASE_DIFFERS.cause]
    (page,) = sampled.channel.alarms
    assert B in page.reason and sampled.days[0].isoformat() in page.reason
    # The first difference answers it, so no later session runs, and nothing reads as settled.
    assert not [key for key in sampled.keys() if sampled.days[1].isoformat() in key]
    assert not [key for key in sampled.keys() if key.startswith("settled/")]


@pytest.mark.parametrize("side", ["recorded", "replayed"])
def test_1_an_order_only_one_side_gives_is_a_difference(sampled: Sampled, side: str) -> None:
    sampled.session(0)
    real = job.emitted_by
    if side == "recorded":
        sampled.patch.setattr(job, "emitted_by", lambda *a: dict(list(real(*a).items())[:1]))
    else:

        def more(*a: object) -> dict:
            found = real(*a)
            name, one = next(iter(found.items()))
            return {**found, f"{name}9": replace(one, client_order_id=f"{name}9")}

        sampled.patch.setattr(job, "emitted_by", more)
    sampled.replayed(B)
    (one,) = record(sampled).decisions
    assert one.end is DecisionReplay.DIFFERS
    assert ("this release gives none" if side == "recorded" else "release's alone") in one.why


def test_1_another_strategys_order_is_not_the_samples(sampled: Sampled) -> None:
    sampled.session(0)
    real = job.emitted_by

    def others(*a: object) -> dict:
        found = real(*a)
        one = next(iter(found.values()))
        return {**found, "x": replace(one, client_order_id="x", strategy="other")}

    sampled.patch.setattr(job, "emitted_by", others)
    sampled.replayed(B)
    assert settled(sampled).orders == 2


def test_1_another_strategys_order_in_the_recorded_ones_is_not_the_samples(
    sampled: Sampled,
) -> None:
    from ithildinruntime.monitoring import paper

    real = paper.emitted_by

    def others(*a: object) -> dict:
        found = real(*a)
        one = next(iter(found.values()))
        return {"x": replace(one, client_order_id="x", strategy="other"), **found}

    sampled.patch.setattr(paper, "emitted_by", others)
    sampled.session(0)
    assert len(_emitted(sampled, 0).decisions[0].orders) == 3
    sampled.replayed(B)
    assert settled(sampled).orders == 2


def test_1_another_strategys_change_moves_an_id_and_no_order_of_the_samples() -> None:
    """`plan_orders` numbers an order across every strategy, so its number is not the sample's."""
    at = datetime(2027, 1, 8, 20, 40, tzinfo=UTC)

    def planned(*legs: tuple[str, str, int]) -> list[OrderIntent]:
        return job._of(
            "chan",
            [
                OrderIntent(
                    order_id(name, at, place),
                    name,
                    InstrumentId(instrument),
                    Decimal(qty),
                    OrderType.MARKET,
                    TimeInForce.CLS,
                )
                for place, (name, instrument, qty) in enumerate(legs, 1)
            ],
        )

    chan = (("chan", "EWA", 3), ("chan", "EWC", -2))
    before = planned(("alpha", "GLD", 1), ("alpha", "USO", 1), *chan)
    assert job._differing(before, planned(("alpha", "GLD", 1), *chan)) == []
    (said,) = job._differing(before, planned(("chan", "EWA", 3), ("chan", "EWC", -1)))
    assert "another qty: -2 recorded and -1 here" in said


def test_1_no_order_compared_is_no_evidence_so_the_replay_stays_owed(sampled: Sampled) -> None:
    sampled.session(0)
    # Neither side holds an order, as on a session whose signal asks for none.
    real = job._of
    sampled.patch.setattr(job, "_of", lambda strategy, orders: real("nobody", orders))
    assert sampled.replayed(B) == 0
    (one,) = record(sampled).decisions
    assert (one.end, one.orders) == (DecisionReplay.EQUAL, 0)
    assert not [key for key in sampled.keys() if key.startswith("settled/")]
    assert causes(sampled) == []
    assert "no evidence" in sampled.said[-1]


# 2. A session whose inputs cannot be read


def _missing_snapshot(sampled: Sampled) -> None:
    at = _decided(sampled)
    run = sampled.days[0].isoformat()
    (sampled.run.store_root / output_key(trading.DEPLOYMENT, run, at, "data", "snapshot")).unlink()


def _missing_strategy(sampled: Sampled) -> None:
    sampled.file.unlink()


def _raises(sampled: Sampled) -> None:
    def broken(*a: object) -> dict:
        raise KeyError("ith-secret")

    sampled.patch.setattr(job, "emitted_by", broken)


def _decided(sampled: Sampled, n: int = 0) -> datetime:
    return load_sessions().session(sampled.days[n]).close


@pytest.mark.parametrize("fault", [_missing_snapshot, _missing_strategy, _raises])
def test_2_an_input_that_cannot_be_read_is_never_equal_and_runs_again_the_next_night(
    sampled: Sampled, fault: Callable[[Sampled], None]
) -> None:
    sampled.session(0)
    fault(sampled)
    assert sampled.replayed(B) == 0
    day = sampled.days[0]
    first = _key(sampled, session_unread_key, B, day, day)
    (one,) = decode(sampled.store.get(first), SessionReplayed).decisions
    assert (one.end, one.orders) == (DecisionReplay.UNREAD, 0)
    assert "ith-" not in one.why
    assert not [key for key in sampled.keys() if not key.startswith(f"{B}/unread/")]
    # The same decisions page once, however many nights and releases cannot read them.
    sampled.replayed(B, at_night(day + timedelta(days=1)))
    sampled.replayed(C, at_night(day + timedelta(days=1)))
    tomorrow = (day + timedelta(days=1)).isoformat()
    assert f"{B}/unread/{tomorrow}/{day.isoformat()}.json" in sampled.keys()
    assert causes(sampled) == [RELEASE_UNREAD.cause]


def test_2_a_session_whose_own_comparison_stored_no_orders_leaves_the_replay_owed(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    sampled.session(1)
    run, at = sampled.days[0].isoformat(), _decided(sampled)
    key = result_key(trading.DEPLOYMENT, run, at, "monitoring/replay")
    (sampled.run.store_root / key).unlink()
    assert sampled.replayed(B) == 0
    assert record(sampled).decisions[0].end is DecisionReplay.UNRECORDED
    assert record(sampled, 1).decisions[0].end is DecisionReplay.EQUAL
    assert causes(sampled) == [RELEASE_UNREAD.cause]
    assert "no later release can mend" in sampled.channel.alarms[0].reason
    assert not [key for key in sampled.keys() if key.startswith("settled/")]


def test_2_a_difference_is_found_past_a_session_that_could_not_be_read(sampled: Sampled) -> None:
    sampled.session(0)
    sampled.session(1)
    _missing_snapshot(sampled)
    changes_an_order(sampled)
    sampled.replayed(B)
    assert differs(sampled).session == sampled.days[1]


def _halts(sampled: Sampled, when: Callable[[datetime], bool] = lambda at: True) -> None:
    """The next release holds another field in a snapshot, so its stages halt on an older one."""
    real = Storage.read_output

    def older(self, key, result, listed, decision_at, entry, **named):  # noqa: ANN001, ANN003, ANN202
        if entry is Snapshot and when(decision_at):
            raise Halt(f"{listed.key} is no Snapshot file this release reads")
        return real(self, key, result, listed, decision_at, entry, **named)

    sampled.patch.setattr(Storage, "read_output", older)


def test_2_a_file_an_older_release_wrote_leaves_the_replay_owed_and_changes_no_order(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    _halts(sampled)
    assert sampled.replayed(B) == 0
    (key,) = sampled.keys()
    assert key.startswith(f"{B}/unread/")
    (one,) = decode(
        sampled.store.get(_key(sampled, session_unread_key, B, sampled.days[0], sampled.days[0])),
        SessionReplayed,
    ).decisions
    assert one.end is DecisionReplay.UNREAD
    assert "halted under this release alone" in one.why and "no Snapshot file" in one.why
    assert causes(sampled) == [RELEASE_UNREAD.cause]


def test_2_a_file_it_cannot_read_never_settles_a_session_that_gave_no_order(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    sampled.session(1)
    at = _decided(sampled, 1)
    _halts(sampled, lambda when: when == at)
    # The strategy's signal asked for no order in the second session.
    real, asked = job._of, f"{at:%Y%m%dT}"
    sampled.patch.setattr(
        job,
        "_of",
        lambda name, orders: [o for o in real(name, orders) if asked not in o.client_order_id],
    )
    sampled.replayed(B)
    assert record(sampled).orders == 2
    assert not [key for key in sampled.keys() if key.startswith("settled/")]
    assert causes(sampled) == [RELEASE_UNREAD.cause]


def test_2_a_replay_that_halted_where_the_session_did_not_is_no_baseline(
    sampled: Sampled,
) -> None:
    from ithildinruntime.monitoring import paper

    sampled.patch.setattr(paper, "_halted_alone", lambda made, stored: True)
    sampled.session(0)
    assert _emitted(sampled, 0).decisions[0].end is Emitted.UNREAD
    sampled.replayed(B)
    assert record(sampled).decisions[0].end is DecisionReplay.UNRECORDED


@pytest.mark.parametrize(
    ("recorded", "here", "end"),
    [
        ("execution/send: x stands: entry 5 did it", "x stands: entry 9 did it", "equal"),
        ("execution/send: x stands: entry 5 did it", "a file this release cannot read", "unread"),
        ("portfolio/portfolio: a file", "a file", "unread"),
        ("execution/send: x", None, "equal"),
    ],
)
def test_2_a_halt_is_judged_against_the_one_the_sessions_own_replay_stored(
    sampled: Sampled, recorded: str, here: str | None, end: str
) -> None:
    """A stage halted in both can still have met a file it cannot read, whatever the orders say."""
    from ithildinruntime.monitoring import paper

    real, words = paper.halts_of, {"now": (recorded,)}
    sampled.patch.setattr(paper, "halts_of", lambda made: real(made) + words["now"])
    sampled.session(0)
    assert _emitted(sampled, 0).decisions[0].halts == (recorded,)
    later = () if here is None else (f"execution/send: {here}",)
    sampled.patch.setattr(job, "halts_of", lambda made: real(made) + later)
    sampled.replayed(B)
    folder = f"{B}/unread/" if end == "unread" else "settled/"
    assert any(key.startswith(folder) for key in sampled.keys())
    assert causes(sampled) == ([RELEASE_UNREAD.cause] if end == "unread" else [])


@pytest.mark.parametrize("stage", [RECOVER_STAGE, SEND_STAGE])
@pytest.mark.parametrize("spoilt", [True, False])
def test_2_a_stage_result_that_is_gone_or_spoilt_leaves_the_decision_unread(
    sampled: Sampled, stage: str, spoilt: bool
) -> None:
    """The replay reads the broker's clock and settings from them, so it cannot run without."""
    sampled.session(0)
    run, at = sampled.days[0].isoformat(), _decided(sampled)
    path = sampled.run.store_root / result_key(trading.DEPLOYMENT, run, at, stage)
    path.unlink()
    if spoilt:
        path.write_bytes(b"{}")
    assert sampled.replayed(B) == 0
    assert not [key for key in sampled.keys() if key.startswith(("settled/", "differs/"))]
    assert causes(sampled) == [RELEASE_UNREAD.cause]


def test_2_a_stage_this_release_added_has_no_stored_result_and_needs_none(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    run, at = sampled.days[0].isoformat(), _decided(sampled)
    (sampled.run.store_root / result_key(trading.DEPLOYMENT, run, at, RISK_STAGE)).unlink()
    assert sampled.replayed(B) == 0
    assert settled(sampled).replayed == 1


def test_2_another_reason_at_the_same_decision_pages_again(sampled: Sampled) -> None:
    sampled.session(0)
    for release, words in ((B, "x"), (C, "x"), (C.replace("c", "d"), "y")):
        sampled.patch.setattr(job, "halts_of", lambda made, words=words: (f"alpha: {words}",))
        sampled.replayed(release)
    assert causes(sampled) == [RELEASE_UNREAD.cause] * 2


def test_2_a_broker_call_the_session_never_made_is_unread_and_no_difference(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    real = release_replay.replay.Replayer.__call__

    def asks(self, inputs, report, judge):  # noqa: ANN001, ANN202
        more = (("execution/send", "account"),)
        return real(self, inputs, report, lambda made: judge(replace(made, unanswered=more)))

    sampled.patch.setattr(release_replay.replay.Replayer, "__call__", asks)
    changes_an_order(sampled)
    sampled.replayed(B)
    assert not [key for key in sampled.keys() if key.startswith("differs/")]
    assert causes(sampled) == [RELEASE_UNREAD.cause]


@pytest.mark.parametrize("fault", ["missing", "no plan this release reads"])
def test_2_a_decided_session_with_no_plan_fails_the_try_and_is_never_dropped(
    sampled: Sampled, fault: str
) -> None:
    from ithildinruntime.core import plan_key

    sampled.session(0)
    sampled.session(1)
    path = sampled.run.store_root / plan_key(trading.DEPLOYMENT, sampled.days[0].isoformat())
    path.unlink()
    if fault != "missing":
        path.write_bytes(b"{}")
    assert sampled.replayed(B) == 1
    assert sampled.keys() == [] and sampled.days[0].isoformat() in sampled.said[-1]


def test_2_a_difference_beside_an_unread_decision_stands_as_the_sessions_result(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    at = _decided(sampled)
    mixed = (
        DecisionReplayed(at - timedelta(minutes=1), DecisionReplay.UNREAD, 0, "a missing file"),
        DecisionReplayed(at, DecisionReplay.DIFFERS, 2, "an order"),
    )
    sampled.patch.setattr(job.ReleaseReplay, "_decisions", lambda *a: mixed)
    sampled.replayed(B)
    # The page names this key, so the result has to be there.
    key = _key(sampled, session_replayed_key, B, sampled.days[0])
    assert record(sampled).decisions == mixed and key in sampled.channel.alarms[0].reason


@pytest.mark.parametrize(
    "file",
    [
        "plan.json",
        "monitoring/replay/result.json",
        "emitted.json",
        "data/snapshot.json",
        "execution/recover/result.json",
        "execution/send/result.json",
    ],
)
def test_2_a_store_that_does_not_answer_fails_the_try_and_stores_nothing(
    sampled: Sampled, file: str
) -> None:
    from ithildinruntime.core import StoreUnavailable

    sampled.session(0)
    real = type(sampled.store).get

    def down(self: object, key: str) -> bytes:
        if key.endswith(file):
            raise StoreUnavailable(key, "no answer")
        return real(self, key)

    sampled.patch.setattr(type(sampled.store), "get", down)
    # One try each, so the test never waits the pauses out.
    sampled.patch.setattr(release_replay.entry, "RETRY", Retry(timedelta(seconds=0.01), 0.01, 0.01))
    clock = Clock(at_night(sampled.days[0]))
    clock.monotonic = lambda: setattr(clock, "elapsed", clock.elapsed + 1) or clock.elapsed  # type: ignore[method-assign]
    assert sampled.replayed(B, clock=clock) == 1
    assert sampled.keys() == []
    assert not (sampled.root / "state" / "done").exists()


# 3 and 5. A release taken first, and one rolled back. `tests/test_retiring_check.py` holds
# the end the supervisor writes from the record these leave.


def test_3_a_release_paper_already_ran_says_the_sample_ends(sampled: Sampled) -> None:
    sampled.session(0, A)
    sampled.session(1, B)
    changes_an_order(sampled)
    sampled.replayed(B)
    assert differs(sampled).session == sampled.days[0]
    (page,) = sampled.channel.alarms
    assert "no rollback brings it back" in page.reason


def test_3_a_fix_that_differs_too_offers_no_rollback_to_the_release_that_traded(
    sampled: Sampled,
) -> None:
    sampled.session(0, A)
    sampled.session(1, B)
    changes_an_order(sampled)
    sampled.replayed(B)
    sampled.replayed(C)
    last = sampled.channel.alarms[-1].reason
    assert C in last and f"run a decision on {B}" in last and "no rollback brings it back" in last
    assert "keeps the sample open" not in last


@pytest.mark.parametrize("settles", [True, False])
def test_5_a_rollback_is_promised_only_to_a_release_known_to_give_every_order(
    sampled: Sampled, settles: bool
) -> None:
    sampled.session(0, A)
    sampled.session(1, B)
    if settles:
        sampled.replayed(B)
    changes_an_order(sampled)
    sampled.replayed(C)
    (page,) = sampled.channel.alarms
    assert f"to {B}, paper keeps the sample open" in page.reason
    assert ("unless that release differs too" in page.reason) is not settles


def test_5_a_release_that_settled_before_a_later_session_is_promised_to_nobody(
    sampled: Sampled,
) -> None:
    """B gave every order of session 0, and nobody has asked it about C's session since."""
    sampled.session(0, A)
    sampled.replayed(B)
    sampled.session(1, C)
    sampled.session(2, B)
    changes_an_order(sampled)
    sampled.replayed(f"sha256:{'d' * 64}")
    (page,) = sampled.channel.alarms
    assert f"to {B}, paper keeps the sample open, unless that release differs too" in page.reason


def test_5_a_release_paper_has_not_run_says_where_to_roll_back_to(sampled: Sampled) -> None:
    sampled.session(0, A)
    changes_an_order(sampled)
    sampled.replayed(B)
    (page,) = sampled.channel.alarms
    assert f"to {A}, paper keeps the sample open" in page.reason
    assert "pin set" in page.step and "promotion pause" in page.step


def test_5_after_a_rollback_the_release_the_sessions_ran_on_owes_nothing(sampled: Sampled) -> None:
    sampled.session(0, A)
    changes_an_order(sampled)
    sampled.replayed(B)
    assert sampled.replayed(A) == 0
    one = settled(sampled, release=A)
    assert (one.sessions, one.replayed, one.orders) == (1, 0, 0)
    assert len(sampled.channel.alarms) == 1


def test_one_release_settles_what_every_earlier_one_owed(sampled: Sampled) -> None:
    sampled.session(0, A)
    sampled.session(1, B)
    sampled.replayed(C)
    one = settled(sampled, 1, C)
    assert (one.ran, one.sessions, one.replayed, one.orders) == ((A, B), 2, 2, 4)


# 6. A replay still running at the session's start


def test_6_a_try_that_is_stopped_goes_on_where_it_left_off(sampled: Sampled) -> None:
    for n in range(3):
        sampled.session(n)
    ran: list[str] = []
    real = job.ReleaseReplay._decisions
    stop = threading.Event()

    def counted(self, strategy, session):  # noqa: ANN001, ANN202
        found = real(self, strategy, session)
        if found is not None:
            ran.append(session.day.isoformat())
        if len(ran) == 1:
            stop.set()
        return found

    sampled.patch.setattr(job.ReleaseReplay, "_decisions", counted)
    assert sampled.replayed(B, stop=stop) == 0
    days = [day.isoformat() for day in sampled.days[:3]]
    assert ran == days[:1]
    assert not (sampled.root / "state" / "done").exists()
    assert "the next one goes on" in sampled.said[-1]
    assert sampled.replayed(B, at_night(sampled.days[2] + timedelta(days=1))) == 0
    assert ran == days
    assert settled(sampled, 2).replayed == 3


def test_6_a_session_stopped_halfway_stores_nothing(sampled: Sampled) -> None:
    sampled.session(0)
    asked: list[int] = []
    real = job._Again.orders

    def slow(self, at, caps):  # noqa: ANN001, ANN202
        asked.append(1)
        return real(self, at, caps)

    sampled.patch.setattr(job._Again, "orders", slow)
    calls = iter([False, True])
    stop = threading.Event()
    sampled.patch.setattr(stop, "is_set", lambda: next(calls, True))
    sampled.replayed(B, stop=stop)
    assert asked == [] and sampled.keys() == []


@pytest.mark.parametrize(
    ("local", "ends"),
    [
        (time(17, 59), None),
        (time(18, 0), time(18, 45)),
        (time(23, 30), time(0, 15)),
        (time(7, 0), time(7, 45)),
        (time(7, 15), time(7, 45)),
        (time(7, 45), None),
        (time(12, 0), None),
    ],
)
def test_6_a_try_ends_before_the_next_session_and_never_starts_beside_one(
    local: time, ends: time | None
) -> None:
    # A Friday in winter, and one night over the change to summer time.
    for day in (date(2027, 1, 8), date(2027, 3, 14)):
        found = release_replay.until(at_night(day, local))
        if ends is None:
            assert found is None
        else:
            assert found is not None
            assert found.astimezone(release_replay._NEW_YORK).time() == ends


def test_6_every_bound_sits_between_a_sessions_stop_and_the_next_ones_start() -> None:
    def minutes(when: ExchangeTime) -> int:
        return when.local.hour * 60 + when.local.minute

    # The longest systemd lets the stop of a session's run take.
    stop = units.STOP_WAITS + units._STOP_ALLOWANCE
    assert minutes(SESSION_STOP) * 60 + stop <= minutes(RELEASE_REPLAY_FIRST) * 60
    # The program ends itself by 07:50, whenever its try started, as every page here says.
    ended = minutes(RELEASE_REPLAY_STOP) + RELEASE_REPLAY_GRACE.total_seconds() / 60
    assert minutes(RELEASE_REPLAY_LAST) < ended == 7 * 60 + 50 < minutes(SESSION_TIMER)
    # The supervisor's page names the last try, and its package imports nothing of `runtime`.
    page = Path(retiring.__file__).read_text()
    assert f"after {RELEASE_REPLAY_LAST.local:%H:%M} New York this morning" in page
    own = (RELEASE_REPLAY_SLICE + RELEASE_REPLAY_GRACE).total_seconds()
    assert max(own, units.RELEASE_REPLAY_CHECK) < units.RELEASE_REPLAY_TIMEOUT
    assert RELEASE_REPLAY_EVERY == timedelta(minutes=15)


@pytest.mark.parametrize("after", [timedelta(minutes=45), timedelta(minutes=44, seconds=59)])
def test_6_a_try_ends_by_its_own_clock_between_two_sessions(
    sampled: Sampled, after: timedelta
) -> None:
    sampled.session(0)
    sampled.session(1)
    clock = Clock(at_night(sampled.days[1]))
    real, began = job.ReleaseReplay._replay, clock.at

    def slow(self, sample, session):  # noqa: ANN001, ANN202
        found = real(self, sample, session)
        clock.at = began + after
        return found

    sampled.patch.setattr(job.ReleaseReplay, "_replay", slow)
    assert sampled.replayed(B, clock=clock) == 0
    over = after == RELEASE_REPLAY_SLICE
    assert (sampled.root / "state" / "done").exists() is not over
    assert len([key for key in sampled.keys() if key.startswith(f"{B}/")]) == (1 if over else 2)
    if over:
        assert "the try's time is over" in sampled.said[-1]
        assert sampled.replayed(B, at_night(sampled.days[1], time(21))) == 0
        assert settled(sampled, 1).replayed == 2


@pytest.mark.parametrize("local", [time(12), time(17, 44), time(7, 45)])
def test_6_a_start_outside_the_night_does_nothing(sampled: Sampled, local: time) -> None:
    sampled.session(0)
    assert sampled.replayed(B, at_night(sampled.days[0], local)) == 0
    assert sampled.keys() == [] and not (sampled.root / "state" / "done").exists()
    assert "is outside 18:00 to 07:45 New York" in sampled.said[-1]


def test_6_a_decision_that_never_returns_ends_the_program_after_its_grace(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    gave_up = threading.Event()
    # The try's 45 minutes and its grace come to a tenth of a second.
    grace = timedelta(seconds=0.1) - RELEASE_REPLAY_SLICE
    sampled.patch.setattr(release_replay, "RELEASE_REPLAY_GRACE", grace)
    sampled.patch.setattr(job.ReleaseReplay, "_decisions", lambda *a: gave_up.wait(30) and None)
    sampled.replayed(B, give_up=gave_up.set)
    assert gave_up.is_set() and sampled.keys() == []


@pytest.mark.parametrize(
    ("start", "longest"),
    [(time(20), 50 * 60), (time(7, 8), 42 * 60), (time(7, 44), 6 * 60)],
)
def test_6_the_program_ends_itself_by_0750_whenever_the_try_started(
    sampled: Sampled, start: time, longest: int
) -> None:
    now = at_night(sampled.days[0], start)
    ends = release_replay.until(now)
    assert ends is not None and release_replay.longest(now, ends) == longest


def test_6_giving_up_ends_the_process_with_1_so_the_unit_fails() -> None:
    code = "from ithildinruntime.runtime import release_replay as r; r._give_up()"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "outlasted the try" in done.stderr


# 7. No sample open


@pytest.mark.parametrize("local", [time(20), time(2)])
def test_7_with_no_sample_open_it_replays_nothing_and_pages_nobody(
    every_session,  # noqa: ANN001
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local: time,
) -> None:
    sampled = _sampled(every_session, tmp_path, monkeypatch, opened=False)
    sampled.session(0)
    before = sorted(sampled.store.list("", None))
    day = sampled.days[0] + timedelta(days=local < time(12))
    assert sampled.replayed(B, at_night(day, local)) == 0
    assert sorted(sampled.store.list("", None)) == before
    assert sampled.channel.alarms == []
    # The night's work is done, so the host starts no second container for this release.
    done = (sampled.root / "state" / "done").read_text()
    assert done == f"{sampled.days[0].isoformat()} {B}\n"


def test_7_a_sample_with_no_decision_yet_owes_nothing(sampled: Sampled) -> None:
    night = at_night(sampled.days[0])
    sampled.plan(sampled.days[0], A)
    assert sampled.replayed(B, night) == 0
    assert sampled.keys() == [] and sampled.channel.alarms == []


@pytest.mark.parametrize("cause", ["retired", "decision_path", "release_changed_orders"])
def test_7_a_sample_that_ended_with_no_verdict_owes_nothing(sampled: Sampled, cause: str) -> None:
    sampled.session(0)
    sampled.end(cause, at_night(sampled.days[0], time(17)))
    sampled.replayed(B)
    assert sampled.keys() == []


@pytest.mark.parametrize("cause", sorted(VERDICT_ENDS))
def test_a_sample_that_ended_with_a_verdict_to_give_keeps_its_debt(
    sampled: Sampled, cause: str
) -> None:
    sampled.session(0)
    sampled.end(cause, at_night(sampled.days[0], time(17)))
    # A session after the end is not the sample's.
    sampled.session(1)
    assert sampled.replayed(B) == 0
    assert settled(sampled).sessions == 1
    # Once a release settled it, a later one owes it nothing.
    kept = sampled.keys()
    assert sampled.replayed(C) == 0
    assert sampled.keys() == kept


def test_a_settlement_from_before_the_last_session_does_not_answer_an_ended_sample(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    sampled.replayed(B)
    sampled.session(1)
    sampled.end(REGISTERED_SIZE, at_night(sampled.days[1], time(17)))
    sampled.replayed(C)
    assert (settled(sampled).sessions, settled(sampled, 1, C).sessions) == (1, 2)


def test_an_ended_sample_a_release_differs_on_waits_for_one_that_gives_every_order(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    sampled.end(REGISTERED_SIZE, at_night(sampled.days[0], time(17)))
    changes_an_order(sampled)
    sampled.replayed(B)
    assert "its verdict waits" in sampled.channel.alarms[0].reason
    from ithildinruntime.monitoring import paper

    sampled.patch.setattr(job, "emitted_by", paper.emitted_by)
    sampled.replayed(C)
    assert settled(sampled, release=C).orders == 2 and len(sampled.channel.alarms) == 1


def test_the_causes_that_leave_a_verdict_are_the_three_sizes() -> None:
    assert {REGISTERED_SIZE, MOST_TRADES, LONGEST_SPAN} == VERDICT_ENDS


# 8. Caps rewritten and a strategy file's bytes changed since a session


def test_8_each_session_is_replayed_on_its_own_caps_and_its_own_hash(sampled: Sampled) -> None:
    sampled.session(0)
    kept = decode_caps(sampled)
    # The owner raises a limit nothing reaches between the sessions, so each names its own caps.
    sampled.session(1, caps=replace(kept, max_order_qty={k: v + 1 for k, v in _limits(kept)}))
    assert _emitted(sampled, 0).caps != _emitted(sampled, 1).caps
    # And then one every order is past, which would refuse them all on today's blob.
    _tight(sampled)
    # A comment changes the file's hash, which each stored file of the sessions names.
    sampled.file.write_bytes(sampled.file.read_bytes() + b"\n# a release added this\n")
    assert sampled.replayed(B) == 0
    assert [record(sampled, n).decisions[0].end for n in (0, 1)] == [DecisionReplay.EQUAL] * 2
    assert settled(sampled, 1).orders == 4


def _limits(caps: HardCaps):  # noqa: ANN201
    return caps.max_order_qty.items()


def _tight(sampled: Sampled) -> None:
    kept = decode_caps(sampled)
    tight = replace(kept, max_order_qty={name: 1 for name in kept.max_order_qty})
    trading._caps(sampled.store, tight, sampled.run.written)


def test_a_session_that_halted_before_it_decided_holds_nothing_to_replay(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    kept = decode_caps(sampled)
    sampled.session(1, caps=replace(kept, max_order_qty={k: 1 for k, _ in _limits(kept)}))
    (one,) = _emitted(sampled, 1).decisions
    assert (one.end, one.orders, one.caps_sha256) == (Emitted.HALTED, (), None)
    assert sampled.replayed(B) == 0
    found = settled(sampled)
    assert (found.through, found.sessions, found.orders) == (sampled.days[0], 1, 2)


def decode_caps(sampled: Sampled):  # noqa: ANN201
    return sampled.run.written[-1]


def _emitted(sampled: Sampled, n: int) -> EmittedOrders:
    from ithildinruntime.core import decode_output

    run, at = sampled.days[n].isoformat(), _decided(sampled, n)
    key = output_key(trading.DEPLOYMENT, run, at, "monitoring/replay", "emitted")
    (found,) = decode_output(sampled.store.get(key), EmittedOrders).entries
    return found


def test_8_the_baseline_holds_what_the_replay_emitted_and_the_caps_it_read(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    found = _emitted(sampled, 0)
    (one,) = found.decisions
    assert (found.session, found.release) == (sampled.days[0], A)
    assert (one.end, len(one.orders)) == (Emitted.REPLAYED, 2)
    assert [sha256_of(caps) for caps in found.caps] == [one.caps_sha256]


# The time limit


def test_a_replay_past_three_quarters_of_its_limit_pages_once_and_stops_at_the_limit(
    sampled: Sampled,
) -> None:
    for n in range(4):
        sampled.session(n)
    # Each session takes 5 hours on the job's own clock, so the second passes 9 hours.
    hours = timedelta(hours=5).total_seconds()
    sampled.replayed(B, step=hours)
    assert causes(sampled) == [RELEASE_REPLAY_TIME.cause] * 2
    near, late = sampled.channel.alarms
    assert "36000 seconds of the 43200" in near.reason and "2 of 4 sessions" in near.reason
    assert "54000 seconds" in late.reason and "3 of 4 sessions" in late.reason
    # The next night's try spends no more on it, and pages nobody again.
    kept = sampled.keys()
    sampled.replayed(B, at_night(sampled.days[3] + timedelta(days=1)), step=hours)
    assert sampled.keys() == kept and len(sampled.channel.alarms) == 2
    # A later release has a limit of its own.
    sampled.replayed(C)
    assert settled(sampled, 3, C).orders == 8


@pytest.mark.parametrize(
    ("spent", "pages"),
    [(32_399, 0), (32_400, 1), (32_401, 1), (43_199, 1), (43_200, 2), (43_201, 2)],
)
def test_each_time_limit_holds_at_its_own_second(sampled: Sampled, spent: int, pages: int) -> None:
    sampled.session(0)
    sampled.session(1)
    sampled.replayed(B, step=spent, stop=_after(sampled, 1))
    # The next try asks what the first session took before it runs the second.
    sampled.replayed(B)
    assert causes(sampled) == [RELEASE_REPLAY_TIME.cause] * pages
    assert bool([key for key in sampled.keys() if key.startswith("settled/")]) is (pages < 2)


def _after(sampled: Sampled, sessions: int) -> threading.Event:
    """A stop that comes once `sessions` results are stored."""
    stop = threading.Event()
    sampled.patch.setattr(stop, "is_set", lambda: len(sampled.keys()) >= sessions)
    return stop


def test_the_nights_a_session_could_not_be_read_count_toward_the_limit(sampled: Sampled) -> None:
    sampled.session(0)
    _missing_snapshot(sampled)
    hours = timedelta(hours=5).total_seconds()
    for n in range(5):
        sampled.replayed(B, at_night(sampled.days[0] + timedelta(days=n)), step=hours)
    assert len([key for key in sampled.keys() if "/unread/" in key]) == 3
    assert causes(sampled).count(RELEASE_REPLAY_TIME.cause) == 2


# Pages


def test_a_page_the_channel_refused_fails_the_try_and_the_next_one_sends_it(
    sampled: Sampled,
) -> None:
    sampled.session(0)
    changes_an_order(sampled)
    sampled.channel.refuse = True
    assert sampled.replayed(B) == 1
    assert differs(sampled).release == B, "the supervisor ends the sample from it all the same"
    assert not (sampled.root / "state" / "done").exists()
    sampled.channel.refuse = False
    assert sampled.replayed(B, at_night(sampled.days[0], time(20, 15))) == 0
    assert causes(sampled) == [RELEASE_DIFFERS.cause]
    assert sampled.replayed(B, at_night(sampled.days[0], time(20, 30))) == 0
    assert len(sampled.channel.alarms) == 1


def test_the_record_of_a_difference_is_stored_before_its_page_goes(sampled: Sampled) -> None:
    """The program can end itself between the two, and the supervisor reads only the record."""
    sampled.session(0)
    changes_an_order(sampled)
    push, stood = sampled.channel.push, []

    def pushes(*said: object, **more: object) -> object:
        stood.append(differs(sampled).release)
        return push(*said, **more)

    sampled.patch.setattr(sampled.channel, "push", pushes)
    assert sampled.replayed(B) == 0
    assert stood == [B]


def test_a_claim_nobody_can_read_pages_once_and_the_night_still_ends(sampled: Sampled) -> None:
    sampled.session(0)
    changes_an_order(sampled)
    sampled.channel.refuse = True
    assert sampled.replayed(B) == 1
    sampled.channel.refuse = False
    (claim,) = sampled.run.store_root.rglob("*release-replay*/claim.json")
    claim.chmod(0o644)
    claim.write_bytes(b"{}")
    assert sampled.replayed(B, at_night(sampled.days[0], time(20, 15))) == 0
    assert causes(sampled) == ["monitoring.claim-unread"]
    assert (sampled.root / "state" / "done").exists()


def test_a_page_claimed_too_lately_to_push_again_keeps_the_night_open(sampled: Sampled) -> None:
    """A claim waits two minutes before another push, which a try can start within."""
    sampled.session(0)
    changes_an_order(sampled)
    sampled.channel.refuse = True
    assert sampled.replayed(B, at_night(sampled.days[0], time(20, 13, 30))) == 1
    sampled.channel.refuse = False
    assert sampled.replayed(B, at_night(sampled.days[0], time(20, 15))) == 1
    assert not (sampled.root / "state" / "done").exists() and sampled.channel.alarms == []
    assert sampled.replayed(B, at_night(sampled.days[0], time(20, 30))) == 0
    assert causes(sampled) == [RELEASE_DIFFERS.cause]


def test_a_store_that_will_not_take_the_baseline_leaves_the_comparison_standing(
    sampled: Sampled,
) -> None:
    from ithildinruntime.core import DecisionResult
    from ithildinruntime.monitoring.paper import PaperReplayStage

    def full(*a: object, **named: object) -> None:
        raise Halt("the store did not take it")

    sampled.patch.setattr(PaperReplayStage, "_beside", full)
    sampled.session(0)
    key = result_key(
        trading.DEPLOYMENT, sampled.days[0].isoformat(), _decided(sampled), "monitoring/replay"
    )
    found = decode(sampled.store.get(key), DecisionResult)
    assert found.halt is None and [ref.key.rpartition("/")[2] for ref in found.outputs] == [
        "replay.json"
    ]
    sampled.replayed(B)
    assert record(sampled).decisions[0].end is DecisionReplay.UNRECORDED


def test_it_writes_only_its_own_records_and_claims(sampled: Sampled) -> None:
    sampled.session(0)
    before = set(sampled.store.list("", None))
    changes_an_order(sampled)
    sampled.replayed(B)
    written = set(sampled.store.list("", None)) - before
    home = f"runs/{trading.DEPLOYMENT}/{sampled.days[0].isoformat()}/monitoring/"
    assert written and all(key.startswith((f"{home}replays/", f"{home}pages/")) for key in written)


def test_a_run_of_no_paper_session_is_not_this_jobs(sampled: Sampled) -> None:
    """A release's own first session needs no replay, and a planless day holds none."""
    sampled.session(0, B)
    sampled.replayed(B)
    assert settled(sampled).replayed == 0
    assert sampled.keys() == [f"settled/{sampled.days[0].isoformat()}/{B}.json"]


def test_a_night_is_named_by_the_date_it_began_on() -> None:
    assert release_replay.night_of(datetime(2027, 1, 9, 6, tzinfo=UTC)) == date(2027, 1, 8)
    assert release_replay.night_of(at_night(date(2027, 1, 8), time(17, 45))) == date(2027, 1, 8)
