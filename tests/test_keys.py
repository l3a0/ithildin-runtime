"""The key builders, one for each row of 08's key table, and the parts they write.

docs/architecture/08-crosscutting-concepts.md's `#### Where each blob is
stored` holds the table. Every key that carries a journal sequence number
pads it to twelve digits.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest

from ithildinruntime import core
from ithildinruntime.core import Mode

AT = datetime(2026, 11, 2, 20, 40, tzinfo=UTC)
FIRED = datetime(2026, 11, 5, 20, 41, 0, 987654, tzinfo=UTC)
HELD = datetime(2026, 11, 2, 20, 40, 1, 123456, tzinfo=UTC)
SHA = "ab" * 32
RUN = "2026-11-02"
DAY, NIGHT = date(2026, 11, 3), date(2026, 11, 4)
DIGEST = f"sha256:{SHA}"

ROWS = [
    (core.plan_key("paper", RUN), "runs/paper/2026-11-02/plan.json"),
    (core.comparison_key("paper", RUN), "runs/paper/2026-11-02/comparison.json"),
    (core.run_halt_key("paper", RUN), "runs/paper/2026-11-02/halt.json"),
    (core.run_caps_prefix("paper", RUN), "runs/paper/2026-11-02/caps/"),
    (core.run_cap_key("paper", RUN, "alpha"), "runs/paper/2026-11-02/caps/alpha.json"),
    (core.run_stop_key("paper", RUN), "runs/paper/2026-11-02/stop.json"),
    (core.drill_faults_key("shadow", RUN), "runs/shadow/2026-11-02/drills/faults.json"),
    (core.drill_move_key("shadow", RUN), "runs/shadow/2026-11-02/drills/move.json"),
    (core.match_prefix("paper", RUN), "runs/paper/2026-11-02/match/"),
    (
        core.match_key("paper", RUN, datetime(2026, 11, 2, 21, 30, 1, 5, tzinfo=UTC)),
        "runs/paper/2026-11-02/match/20261102T213001.000005Z.json",
    ),
    (core.lone_leg_prefix("paper", RUN), "runs/paper/2026-11-02/execution/lone-legs/"),
    (
        core.lone_leg_key("paper", RUN, datetime(2026, 11, 2, 21, 30, 1, 5, tzinfo=UTC)),
        "runs/paper/2026-11-02/execution/lone-legs/20261102T213001.000005Z.json",
    ),
    (core.starts_prefix("paper", RUN), "runs/paper/2026-11-02/starts/"),
    (
        core.supervisor_start_key("paper", RUN, "b00t-1", 7),
        "runs/paper/2026-11-02/starts/b00t-1/000007.json",
    ),
    (
        core.result_key("paper", RUN, AT, "data"),
        "runs/paper/2026-11-02/20261102T204000Z/data/result.json",
    ),
    (
        core.output_key("paper", RUN, AT, "data", "snapshot"),
        "runs/paper/2026-11-02/20261102T204000Z/data/snapshot.json",
    ),
    (
        core.valuation_key("paper", RUN, AT),
        "runs/paper/2026-11-02/20261102T204000Z/execution/recover/valuation.json",
    ),
    (
        core.broker_read_key("paper", RUN, AT, 1),
        "runs/paper/2026-11-02/20261102T204000Z/execution/send/broker-read-1.json",
    ),
    (
        core.lookup_key("paper", RUN, AT, "execution/recover", 3),
        "runs/paper/2026-11-02/20261102T204000Z/execution/recover/lookup-3.json",
    ),
    (
        core.start_lookup_key("paper", RUN, AT, HELD, 2),
        "runs/paper/2026-11-02/20261102T204000Z/execution/start/20261102T204001.123456Z-lookup-2.json",
    ),
    (
        core.sync_capture_key("paper", RUN, AT, HELD, "account", 1),
        "runs/paper/2026-11-02/20261102T204000Z/execution/sync/20261102T204001.123456Z-account-1.json",
    ),
    (
        core.sync_capture_key("paper", RUN, AT, HELD, "lookup", 2),
        "runs/paper/2026-11-02/20261102T204000Z/execution/sync/20261102T204001.123456Z-lookup-2.json",
    ),
    (
        core.attempt_key("paper", RUN, AT, "data", "snapshot", 2),
        "runs/paper/2026-11-02/20261102T204000Z/data/snapshot.attempt-2.json",
    ),
    (
        core.takeover_key("paper", RUN, HELD),
        "runs/paper/2026-11-02/execution/takeovers/20261102T204001.123456Z.json",
    ),
    (
        core.takeover_key("paper", RUN, HELD, 2),
        "runs/paper/2026-11-02/execution/takeovers/20261102T204001.123456Z.attempt-2.json",
    ),
    (
        core.claim_key("paper", RUN, AT),
        "runs/paper/2026-11-02/20261102T204000Z/execution/send/claim.json",
    ),
    (
        core.capture_claim_key("paper", RUN, AT, "data"),
        "runs/paper/2026-11-02/20261102T204000Z/data/claim.json",
    ),
    (
        core.capture_claim_key("paper", RUN, AT, "execution/close"),
        "runs/paper/2026-11-02/20261102T204000Z/execution/close/claim.json",
    ),
    (core.journal_entry_key("paper1", 42), "journal/paper1/000000000042.json"),
    (core.journal_prefix("paper1"), "journal/paper1/"),
    (core.checkpoint_key("paper1", 42), "journal/paper1/checkpoints/000000000042.json"),
    (
        core.journal_page_claim_key("paper", "paper1", "entry-42"),
        "flags/paper/journal.paper1/entry-42/claim.json",
    ),
    (core.book_snapshot_key("paper1", 42), "accounts/paper1/books/000000000042.json"),
    (core.sim_account_key("sim1", 3), "sim/sim1/000000000003.json"),
    (core.plan_lease_key("paper", RUN), "leases/plans/paper/2026-11-02.json"),
    (core.account_lease_key("paper1"), "leases/accounts/paper1.json"),
    (core.kill_switch_key("paper1"), "accounts/paper1/switch.json"),
    (core.loss_stop_key("paper1"), "accounts/paper1/stop.json"),
    (
        core.account_halt_key("paper1", "execution", "cancel", FIRED, 1),
        "accounts/paper1/halts/execution-cancel-20261105T204100Z-1.json",
    ),
    (core.account_halts_prefix("paper1"), "accounts/paper1/halts/"),
    (
        core.strategy_halts_prefix("paper1", "bollinger"),
        "accounts/paper1/strategies/bollinger/halts/",
    ),
    (core.off_switch_key("paper1", "bollinger"), "accounts/paper1/strategies/bollinger/off.json"),
    (
        core.strategy_halt_key("paper1", "bollinger", "risk", "loss", FIRED, 2),
        "accounts/paper1/strategies/bollinger/halts/risk-loss-20261105T204100Z-2.json",
    ),
    (core.caps_key("paper1"), "accounts/paper1/caps.json"),
    (core.override_key("paper1", SHA), f"accounts/paper1/overrides/{SHA}.json"),
    (core.samples_prefix("paper1"), "accounts/paper1/samples/"),
    (core.sample_opened_key("paper1", "chan-1"), "accounts/paper1/samples/chan-1/opened.json"),
    (core.sample_ended_key("paper1", "chan-1"), "accounts/paper1/samples/chan-1/ended.json"),
    (
        core.release_replays_prefix("paper", RUN, "chan-1"),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/",
    ),
    (
        core.release_replay_prefix("paper", RUN, "chan-1", DIGEST),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/{DIGEST}/",
    ),
    (
        core.session_replayed_key("paper", RUN, "chan-1", DIGEST, DAY),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/{DIGEST}/2026-11-03.json",
    ),
    (
        core.session_unread_key("paper", RUN, "chan-1", DIGEST, DAY, NIGHT),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/{DIGEST}/unread/2026-11-04/2026-11-03.json",
    ),
    (
        core.release_differs_prefix("paper", RUN, "chan-1"),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/differs/",
    ),
    (
        core.release_differs_key("paper", RUN, "chan-1", DIGEST),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/differs/{DIGEST}.json",
    ),
    (
        core.replays_settled_prefix("paper", RUN, "chan-1"),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/settled/",
    ),
    (
        core.replay_settled_key("paper", RUN, "chan-1", DAY, DIGEST),
        f"runs/paper/{RUN}/monitoring/replays/chan-1/settled/2026-11-03/{DIGEST}.json",
    ),
    (core.release_key("paper1", SHA), f"accounts/paper1/releases/{SHA}.json"),
    (
        core.ping_entry_key("paper", RUN, AT),
        "runs/paper/2026-11-02/monitoring/pings/20261102T204000Z.json",
    ),
    (core.load_claim_key("journal", "1x"), "load/journal-1x/claim.json"),
    (core.load_sent_key("journal", "1x"), "load/journal-1x/sent.json"),
    (
        core.heartbeat_key("paper", "data", HELD),
        "heartbeats/paper/data/20261102T204001.123456Z.json",
    ),
    (
        core.restart_key("paper", RUN, "data", "boot7", 12),
        "restarts/paper/2026-11-02/data/boot7/000012.json",
    ),
    (core.release_pin_key(), "release/pin.json"),
    (core.bundle_pin_key(), "release/bundle.json"),
    (core.bundle_key(SHA), f"release/bundles/{SHA}"),
    (core.deploy_record_key(f"sha256:{SHA}"), f"release/deploys/sha256:{SHA}.json"),
    (core.blocked_record_key(f"sha256:{SHA}"), f"release/blocked/sha256:{SHA}.json"),
    (core.promotion_record_key(f"sha256:{SHA}"), f"release/promotions/sha256:{SHA}.json"),
    (core.promotion_pause_key(), "release/promotion-pause.json"),
    (core.pin_change_key(HELD), "release/changes/20261102T204001.123456Z.json"),
    (core.pin_changes_prefix(), "release/changes/"),
    (core.drill_record_key("push-topic", HELD), "drills/push-topic/20261102T204001.123456Z.json"),
]


@pytest.mark.parametrize(("built", "expected"), ROWS, ids=[e for _, e in ROWS])
def test_each_builder_writes_its_rows_key(built: str, expected: str) -> None:
    assert built == expected


@pytest.mark.parametrize(
    "builder", [core.journal_entry_key, core.checkpoint_key, core.book_snapshot_key]
)
def test_every_sequence_number_is_padded_to_twelve_digits_and_sorts(builder) -> None:
    keys = [builder("paper1", n) for n in (1000, 999, 1, 10**12 - 1)]
    assert all(len(k.rsplit("/", 1)[1]) == len("000000000000.json") for k in keys)
    assert sorted(keys) == [builder("paper1", n) for n in (1, 999, 1000, 10**12 - 1)]
    with pytest.raises(ValueError):
        builder("paper1", 10**12)
    with pytest.raises(ValueError):
        builder("paper1", -1)


def test_the_run_part_names_a_session_or_a_backtests_span() -> None:
    assert core.run_part(Mode.PAPER, date(2026, 11, 2), date(2026, 11, 2)) == "2026-11-02"
    span = core.run_part(Mode.BACKTEST, date(2006, 4, 26), date(2012, 4, 9))
    assert span == "2006-04-26_2012-04-09"
    with pytest.raises(ValueError):
        core.run_part(Mode.LIVE, date(2026, 11, 2), date(2026, 11, 3))
    with pytest.raises(ValueError):
        core.run_part(Mode.BACKTEST, date(2026, 11, 3), date(2026, 11, 2))


def test_the_time_parts_are_utc_and_sort_in_order() -> None:
    assert core.decision_part(AT) == "20261102T204000Z"
    assert core.timestamp_part(FIRED) == "20261105T204100Z"
    assert core.utc_time_part(HELD) == "20261102T204001.123456Z"
    later = HELD + timedelta(microseconds=1)
    assert core.utc_time_part(HELD) < core.utc_time_part(later)
    with pytest.raises(ValueError):
        core.decision_part(HELD)
    with pytest.raises(ValueError):
        core.decision_part(datetime(2026, 11, 2, 20, 40))
    with pytest.raises(ValueError):
        core.utc_time_part(datetime(2026, 11, 2, 15, 40, tzinfo=timezone(timedelta(hours=-5))))


@pytest.mark.parametrize(
    "build",
    [
        lambda: core.plan_key("../paper", RUN),
        lambda: core.plan_key("paper/x", RUN),
        lambda: core.plan_key("", RUN),
        lambda: core.plan_key("paper", "20261102"),
        lambda: core.result_key("paper", RUN, AT, "execution//send"),
        lambda: core.output_key("paper", RUN, AT, "data", "a b"),
        lambda: core.override_key("paper1", "AB" * 32),
        lambda: core.attempt_key("paper", RUN, AT, "data", "snapshot", 1),
        lambda: core.broker_read_key("paper", RUN, AT, 0),
        lambda: core.sim_account_key("sim1", 10**12),
        lambda: core.restart_key("paper", RUN, "data", "boot7", 1_000_000),
        lambda: core.supervisor_start_key("paper", RUN, "boot/7", 1),
        lambda: core.supervisor_start_key("paper", RUN, "boot7", 1_000_000),
        lambda: core.account_halt_key("paper1", "execution", "cancel", FIRED, 0),
        lambda: core.run_cap_key("paper", RUN, "../halt"),
        lambda: core.run_cap_key("paper", RUN, ""),
    ],
)
def test_a_part_that_would_break_a_key_is_refused(build) -> None:
    with pytest.raises(ValueError):
        build()


@pytest.mark.parametrize(
    "build",
    [
        lambda: core.output_key("paper", RUN, AT, "data", "snapshot.attempt-2"),
        lambda: core.output_key("paper", RUN, AT, "data", "result"),
        lambda: core.output_key("paper", RUN, AT, "execution/send", "claim"),
        lambda: core.output_key("paper", RUN, AT, "execution/send", "broker-read-1"),
        lambda: core.output_key("paper", RUN, AT, "execution/recover", "lookup-1"),
        lambda: core.attempt_key("paper", RUN, AT, "data", "snap.x", 2),
        lambda: core.account_halt_key("paper1", "data-worker", "stale", FIRED, 1),
        lambda: core.account_halt_key("paper1", "data", "worker-stale", FIRED, 1),
        lambda: core.strategy_halt_key("paper1", "s", "risk", "loss-stop", FIRED, 1),
        lambda: core.load_claim_key("a-b", "c"),
        lambda: core.load_sent_key("a", "b-c"),
        lambda: core.account_halt_key("paper1", "a..b", "c", FIRED, 1),
    ],
)
def test_a_name_that_would_spell_another_rows_key_is_refused(build) -> None:
    with pytest.raises(ValueError):
        build()


def test_an_output_named_as_a_read_of_the_brokers_clock_is_refused() -> None:
    order = core.order_id("chan", AT, 1)
    with pytest.raises(ValueError, match="cannot be part of a key"):
        core.output_key("paper", RUN, AT, "execution/send", f"clock-{order}-1")
    # A name no read of the clock can take stays free.
    core.output_key("paper", RUN, AT, "execution/send", "clock-near-1")


def test_a_strategy_whose_name_holds_a_dot_has_a_key_for_its_read_of_the_clock() -> None:
    order = core.order_id("pairs.v2", AT, 1)
    key = core.clock_key("paper", RUN, AT, "execution/send", order, 1)
    assert key.endswith(f"/execution/send/clock-{order}-1.json")


def test_an_output_name_may_hold_a_dash() -> None:
    key = core.output_key("paper", RUN, AT, "alpha/bollinger", "signal-records")
    assert key == "runs/paper/2026-11-02/20261102T204000Z/alpha/bollinger/signal-records.json"


# The platform's stamp, which is an order's client order id (#142, item 7).

STAMPED = datetime(2026, 10, 1, 19, 40, tzinfo=UTC)
NAMED = [
    "a",
    "chan_bollinger",
    "a-b",
    "a.b",
    "9_-.x",
    "ith-a",
    "a-20261001T194000Z-01",
    "a-20261001T194000Z",
    "a--b-",
]


@pytest.mark.parametrize("strategy", NAMED)
@pytest.mark.parametrize("place", [1, 2, 10, 99])
def test_a_stamp_reads_back_for_each_name_the_strategy_reader_accepts(
    strategy: str, place: int
) -> None:
    assert core.read_order_id(core.order_id(strategy, STAMPED, place)) == (strategy, STAMPED, place)


def test_a_stamp_is_written_one_way() -> None:
    made = core.order_id("chan_bollinger", STAMPED, 1)
    assert made == "ith-chan_bollinger-20261001T194000Z-01"
    assert len(made) == 38
    assert core.order_id("a", STAMPED, 99) == "ith-a-20261001T194000Z-99"


def test_a_stamp_has_at_most_128_characters() -> None:
    longest = core.order_id("a" * 104, STAMPED, 1)
    assert len(longest) == 128
    assert core.read_order_id(longest) == ("a" * 104, STAMPED, 1)
    with pytest.raises(core.Halt, match="has 129 characters, past 128"):
        core.order_id("a" * 105, STAMPED, 1)
    with pytest.raises(core.Halt, match="is not an order id the platform writes"):
        core.read_order_id(longest.replace("ith-a", "ith-aa"))


@pytest.mark.parametrize("place", [0, -1, 100, True, "1", 1.0, None])
def test_a_stamp_takes_a_place_from_1_to_99(place: object) -> None:
    with pytest.raises(core.Halt, match="not a whole number from 1 to 99"):
        core.order_id("a", STAMPED, place)  # type: ignore[arg-type]


@pytest.mark.parametrize("strategy", ["", "a b", "-a", "a..b", "a/b", "é", "a\n", None])
def test_a_stamp_takes_a_name_the_strategy_reader_accepts(strategy: object) -> None:
    with pytest.raises(core.Halt, match="cannot be part of an order id"):
        core.order_id(strategy, STAMPED, 1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "at",
    [
        STAMPED.replace(microsecond=1),
        STAMPED.replace(tzinfo=None),
        STAMPED.astimezone(timezone(timedelta(hours=1))),
        None,
    ],
)
def test_a_stamp_takes_a_decision_time(at: object) -> None:
    with pytest.raises(core.Halt, match="an order id names no decision"):
        core.order_id("a", at, 1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        "",
        None,
        7,
        "ith-a-20261001T194000Z",
        "ith-a-20261001T194000Z-",
        "ith-a-20261001T194000Z-00",
        "ith-a-20261001T194000Z-1",
        "ith-a-20261001T194000Z-100",
        "ith-a-20261001T194000Z-0x",
        "ith-a-20261001T194000-01",
        "ith-a-2026101T194000Z-01",
        "ith-a-20261301T194000Z-01",
        "ith-a-20261001T250000Z-01",
        "ith--20261001T194000Z-01",
        "ith-20261001T194000Z-01",
        "ITH-a-20261001T194000Z-01",
        "xith-a-20261001T194000Z-01",
        "a-20261001T194000Z-01",
        "ith-a..b-20261001T194000Z-01",
        "ith-a b-20261001T194000Z-01",
        "ith-a-20261001T194000Z-01\n",
        " ith-a-20261001T194000Z-01",
        "ith-a-２20261001T194000Z-01",
        "ith-a-20261001T194000Z-١١",
    ],
)
def test_a_malformed_stamp_is_refused(bad: object) -> None:
    with pytest.raises(core.Halt, match="is not an order id the platform writes"):
        core.read_order_id(bad)  # type: ignore[arg-type]


def test_explain_command_quotes_an_id_a_shell_would_split_and_leaves_a_plain_one() -> None:
    """#638: the stall alarm and `ithildin status` print this line for a person to paste."""
    from ithildinruntime.core import explain_command

    plain = explain_command("a", "shadow", "r", "20261201T194000Z", "execution/send/wait-halt")
    assert plain == (
        "ithildin halt explain --account a shadow/r/20261201T194000Z/execution/send/wait-halt"
    )
    odd = explain_command("a", "shadow", "r", "20261201T194000Z", "x; rm -rf ~")
    assert odd.endswith(" 'shadow/r/20261201T194000Z/x; rm -rf ~'")
