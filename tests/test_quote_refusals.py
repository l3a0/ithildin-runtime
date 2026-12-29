"""The measurement of how often recorded quotes would be refused, #133's item 3.

Every price is made up. Each made-up session holds one kind of refusal, so a
count in what the command prints names the session that made it.
"""

from __future__ import annotations

import io
from collections.abc import Iterable
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderBucket
from ithildinruntime.core import (
    BeforeClose,
    ExchangeTime,
    Halt,
    InstrumentId,
    Mode,
    build_plan,
    quote_faults,
    to_utc,
)
from ithildinruntime.data import load_master
from ithildinruntime.data.reference import QUOTE_SOURCE, QuoteKind, QuoteKindRow, QuoteKinds
from ithildinruntime.runtime import quote_refusals as qr
from tests.support import lake as lakes
from tests.support.gates import DECISION
from tests.support.quotes import MAX_AGE, quote
from tests.support.sealed import BIDS, close_row, part_key, partition, row
from tests.support.segments import DAY, DAYS, GLD, TABLE, USO
from tests.test_data_source import Clock

MINUTE = timedelta(minutes=1)
SECOND = timedelta(seconds=1)
FIRST = DAYS.index(DAY)
PLAIN, FLAGS, STAMPS, UNLISTED, UNSHARED = DAYS[FIRST : FIRST + 5]
LAST = UNSHARED
BOTH = ("GLD", "USO")
EMPTY = QuoteKinds(())


def at(day: date) -> datetime:
    return to_utc(day, BeforeClose(20), TABLE)


def rows(
    t: str, day: date, backs: Iterable[int], *, before: datetime | None = None, **newest: object
) -> list[dict[str, object]]:
    """One row a minute, `backs` minutes before the decision, each a cent wide.

    The decision is close−20 unless `before` names another. The newest row takes
    `newest`'s changes. Each row's sides are stamped at its minute, and its
    capture lands a second later.
    """
    backs = sorted(backs)
    made = []
    decision = at(day) if before is None else before
    for back in backs:
        changes = newest if back == backs[0] else {}
        made.append(row(t, decision - back * MINUTE, **({"ask": BIDS[t] + 0.01} | changes)))
    return made


def millis(when: datetime) -> int:
    return int(when.timestamp() * 1000)


@pytest.fixture
def lake(built_lake: Path, tmp_path: Path) -> Path:
    small = lakes.copy_lake(built_lake, tmp_path / "small", kept=())
    for day in (PLAIN, FLAGS, STAMPS, UNLISTED, UNSHARED):
        made = {t: rows(t, day, range(1, 31)) for t in BOTH}
        if day == PLAIN:
            made["USO"] = rows("USO", day, range(1, 31), ask_size=None)
        if day == FLAGS:
            # A zero bid size, and a bid stamped exactly at its capture, which is not later.
            stamp = at(day) - MINUTE
            made["GLD"] = rows(
                "GLD", day, range(1, 31), bid_size=0, bid_time=millis(stamp + SECOND)
            )
            made["USO"] = rows("USO", day, range(1, 31), ask=38.99, security_status="Halted")
        if day == STAMPS:
            stamp = at(day) - MINUTE
            made["GLD"] = rows(
                "GLD", day, range(1, 31), bid_time=millis(stamp + 3 * SECOND), ask_size=0
            )
            # Exactly the clock bound after its capture, which the check passes.
            made["USO"] = rows(
                "USO", day, range(1, 31), ask_time=millis(stamp + 2 * SECOND), bid_size=None
            )
        if day == UNLISTED:
            del made["USO"]
        if day == UNSHARED:
            # GLD's quote at eight minutes has a zero bid size and passes at the decision, and
            # at the cutoff it is past the widest age.
            gld = rows("GLD", day, (1,)) + rows("GLD", day, (8,), bid_size=0)
            made = {"GLD": gld, "USO": rows("USO", day, (2, 8))}
        session = TABLE.session(day)
        for t, held in made.items():
            partition(small, t, *held, close_row(t, session.close), day=day)
    return small


def run(lake: Path, tmp_path: Path, *args: str, kinds: QuoteKinds = EMPTY) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = qr.main(
        [
            "--lake",
            str(lake),
            "--instruments",
            *BOTH,
            "--from",
            str(PLAIN),
            "--through",
            str(LAST),
            *args,
        ],
        kinds=kinds,
        clock=Clock(),
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def measured(lake: Path, tmp_path: Path) -> qr.Measurement:
    return qr.measure(
        FolderBucket(lake),
        tmp_path / "mirror",
        [GLD, USO],
        PLAIN,
        LAST,
        normal_status="Normal",
        clock=Clock(),
        master=load_master(),
        kinds=EMPTY,
    )


def days(m: qr.Measurement, age: int, spread: Decimal, moment: int) -> dict[date, set[str]]:
    """The reasons each refused session gave."""
    out = {}
    for d in m.days:
        if found := d.refused(age, spread, moment):
            out[d.session.day] = {f"{r}, {i}" if i else r for r, i in found}
    return out


def test_the_steps_are_the_ones_written_on_the_issue() -> None:
    assert qr.AGES == (10, 15, 30, 45, 60, 75, 90, 105, 120, 150, 180, 240, 300, 600, 900)
    assert [str(s) for s in qr.SPREADS] == [
        "0.00002",
        "0.00005",
        "0.0001",
        "0.0002",
        "0.0005",
        "0.001",
        "0.002",
        "0.005",
        "0.01",
    ]
    assert (qr.DECISION, qr.SEND, qr.CUTOFF) == (BeforeClose(20), 30 * SECOND, BeforeClose(12))


def test_a_quote_a_minute_old_passes_at_75_seconds_and_not_60(measured: qr.Measurement) -> None:
    widest = qr.SPREADS[-1]
    assert days(measured, 60, widest, 0)[PLAIN] == {"too old, GLD", "too old, USO"}
    assert PLAIN not in days(measured, 75, widest, 0)


def test_each_moment_adds_its_own_seconds(measured: qr.Measurement) -> None:
    widest = qr.SPREADS[-1]
    # Stamped 60 seconds before the decision, with the clock bound of one second.
    assert PLAIN in days(measured, 90, widest, 1) and PLAIN not in days(measured, 105, widest, 1)
    # The cutoff is 480 seconds after the decision.
    assert PLAIN in days(measured, 300, widest, 2) and PLAIN not in days(measured, 600, widest, 2)
    (day,) = [d for d in measured.days if d.session.day == PLAIN]
    assert day.moments == (at(PLAIN), at(PLAIN) + 30 * SECOND, at(PLAIN) + 8 * MINUTE)


def test_each_spread_refuses_the_legs_wider_than_it(measured: qr.Measurement) -> None:
    # A cent on 160 and on 39, a share of about 0.0000625 and 0.000256.
    assert days(measured, 900, Decimal("0.00005"), 0)[PLAIN] == {"too wide, GLD", "too wide, USO"}
    assert days(measured, 900, Decimal("0.0002"), 0)[PLAIN] == {"too wide, USO"}
    assert PLAIN not in days(measured, 900, Decimal("0.0005"), 0)


def test_each_reason_names_its_instrument(measured: qr.Measurement) -> None:
    got = days(measured, 900, qr.SPREADS[-1], 0)
    assert got[FLAGS] == {"crossed, USO", "status not normal, USO"}
    assert got[STAMPS] == {"a stamp after its capture, GLD"}
    assert got[UNLISTED] == {"partitions not listed"}
    assert set(got) == {FLAGS, STAMPS, UNLISTED}


def test_each_age_is_its_own_read(measured: qr.Measurement) -> None:
    """A small age stops the walk before the capture both legs share."""
    widest = qr.SPREADS[-1]
    for age in (10, 45, 60, 105):
        assert days(measured, age, widest, 0)[UNSHARED] == {"no capture every instrument shares"}
    for age in (120, 300):
        assert days(measured, age, widest, 0)[UNSHARED] == {"too old, GLD", "too old, USO"}
    assert UNSHARED not in days(measured, 600, widest, 0)


def test_what_it_prints(lake: Path, tmp_path: Path) -> None:
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal")
    assert (code, err) == (0, "")
    assert "exploratory" in out.splitlines()[0]
    tables = [line for line in out.splitlines() if line.startswith("**Table:**")]
    assert len(tables) == 6 and all(line.endswith("exploratory") for line in tables)
    assert "at the decision, 3 of 5 sessions are refused" in out
    for line in (
        "| a stamp after its capture | GLD 1 |",
        "| crossed | USO 1 |",
        "| partitions not listed | 1 |",
        "| status not normal | USO 1 |",
    ):
        assert line in out
    assert (
        "| 60 | 5 of 5, 4 for age: no capture every instrument shares, 1; too old, GLD 3, USO 3 |"
    ) in out
    assert "| 75 | 4 of 5, 1 for age: no capture every instrument shares, 1 | 5 of 5, 4 for" in out
    assert "| 600 | 3 of 5 | 3 of 5 | 4 of 5, 1 for age: too old, GLD 1, USO 1 |" in out
    assert "| 0.0001 | 5 of 5, 3 for the spread: too wide, USO 3 |" in out
    assert "| 0.0005 | 3 of 5 |" in out
    assert "| Reason | Count |" in out
    assert (
        "**Table:** Sessions refused at each age, with the spread at its widest step of 0.01, then "
        "those refused for age, with the reasons of age by instrument and session, or by session "
        "for a fault of the read, exploratory"
    ) in out
    assert (
        "A reason a quote gives counts once for each instrument and session it refuses, and "
        "each kind of fault of the read once for each session."
    ) in out
    assert "the sessions refused for age include any that another reason refuses as well" in out
    assert qr.PLAN in out
    # 1 − 0.05 ** (1 / 5) is 0.4507, the share five sessions with none refused still allow.
    assert "5 sessions is a short record. A step that refuses none of them still allows a " in out
    assert (
        "true share as high as 45.1%, the one-sided 95% bound 1 − 0.05^(1/n) for sessions drawn "
        "independently. Sessions in a row are not independent, so the true bound is likely wider."
    ) in out
    assert "the send 30 seconds after the decision is a stand-in" in out
    assert "Refused at the cutoff at close−12, a proposal |" in out
    assert "| A bid or ask stamp later than its capture | 2 of 8 |" in out
    assert (
        "| The same, by more than the clock bound of 1 second, which the check refuses | 1 of 8 |"
    ) in out
    assert "| A bid or ask size of zero | 3 of 8 |" in out
    assert "| A bid or ask size that is missing | 2 of 8 |" in out
    assert "| Either, passing every check at the widest steps at the decision | 4 of 5 |" in out
    assert "| `security_status` of 'Halted' | 1 of 8 |" in out
    assert "| `security_status` of 'Normal' | 7 of 8 |" in out
    assert "| `realtime` of True | 8 of 8 |" in out
    assert f"| partitions not listed | {UNLISTED} | {', '.join(map(str, qr.AGES))} |" in out
    assert (
        f"| no capture every instrument shares | {UNSHARED} | 10, 15, 30, 45, 60, 75, 90, 105 |"
        in out
    )
    assert "stand-in on 5 of 5 sessions. It states the normal status 'Normal', and a" in out
    # GLD's quote is a minute old at the decision on three sessions, and eight on one.
    for i in BOTH:
        assert f"| {i} | 4 | 60.000 | 60.000 | 480.000 | 59.000 | 59.000 | 479.000 |" in out
    for price in ("160", "39.0", "38.99"):
        assert price not in out


def test_a_tracked_row_takes_the_place_of_the_stand_in(lake: Path, tmp_path: Path) -> None:
    kind = QuoteKind(
        "consolidated quote", "consolidated sale", "consolidated", "shares", "Halted", "a close"
    )
    kinds = QuoteKinds((QuoteKindRow(PLAIN, QUOTE_SOURCE, FLAGS, FLAGS, kind, "a test"),))
    m = qr.measure(
        FolderBucket(lake),
        tmp_path / "m",
        [GLD, USO],
        PLAIN,
        LAST,
        normal_status="Normal",
        clock=Clock(),
        master=load_master(),
        kinds=kinds,
    )
    assert [d.stand_in for d in m.days] == [True, False, True, True, True]
    shown = qr.render(m)
    assert "a stand-in on 4 of 5 sessions." in shown
    assert "unstated kind. The tracked row of quote_kinds.csv covers the rest." in shown
    assert days(m, 900, qr.SPREADS[-1], 0)[FLAGS] == {"crossed, USO", "status not normal, GLD"}


def test_a_session_the_copy_does_not_hold_stops_the_run(lake: Path, tmp_path: Path) -> None:
    past = DAYS[FIRST + 5]
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal", "--through", str(past))
    assert (code, out) == (1, "")
    assert err == (
        f"quote_refusals: the manifest lists no sealed quotes of GLD, USO for {past}, so a "
        "decision that day would not take the sealed read\n"
    )


@pytest.mark.parametrize("ticker", BOTH)
def test_a_damaged_partition_stops_the_run(lake: Path, tmp_path: Path, ticker: str) -> None:
    path = lake / part_key(ticker, PLAIN)
    path.write_bytes(path.read_bytes() + b"x")
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal")
    assert (code, out) == (1, "") and err.startswith(f"quote_refusals: on {PLAIN}, ")
    assert "SHA-256" in err and str(lake) not in err


def test_the_tracked_row_on_every_session_says_so(lake: Path, tmp_path: Path) -> None:
    kind = QuoteKind(
        "consolidated quote", "consolidated sale", "consolidated", "shares", "Normal", "a close"
    )
    kinds = QuoteKinds((QuoteKindRow(PLAIN, QUOTE_SOURCE, PLAIN, LAST, kind, "a test"),))
    code, out, err = run(lake, tmp_path, kinds=kinds)
    assert (code, err) == (0, "")
    assert "The tracked row of quote_kinds.csv covers every session." in out
    assert "stand-in on" not in out


def test_a_reason_both_sides_give_counts_once(measured: qr.Measurement) -> None:
    (day,) = [d for d in measured.days if d.session.day == PLAIN]
    zero = replace(day.widest.quotes[GLD], bid=Decimal(0), ask=Decimal(0))
    read = replace(day.widest, quotes={**day.widest.quotes, GLD: zero})
    bare = replace(day, reads={age: read for age in qr.AGES})
    found = bare.refused(900, qr.SPREADS[-1], 0)
    assert found[("a side missing or not above zero", "GLD")] == 1


def test_a_missing_partition_stops_the_run(lake: Path, tmp_path: Path) -> None:
    (lake / part_key("USO", PLAIN)).unlink()
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal")
    assert (code, out) == (1, "") and err.startswith(f"quote_refusals: on {PLAIN}, ")
    assert err.endswith("so the data is not ready\n")


@pytest.mark.parametrize("n", [1, 5, 18, 34, 600])
def test_the_bound_is_rounded_up(n: int) -> None:
    # 1 − 0.05 ** (1 / n): 0.95, 0.4507, 0.1533, 0.0843 and 0.0050.
    assert qr._bound(n) == {1: "95.0%", 5: "45.1%", 18: "15.4%", 34: "8.5%", 600: "0.5%"}[n]


def test_a_fault_of_the_read_counts_once_for_its_session(measured: qr.Measurement) -> None:
    (day,) = [d for d in measured.days if d.session.day == PLAIN]
    twice = ("q/GLD is quarantined in marketlake", "q/USO is quarantined in marketlake")
    read = replace(day.widest, quotes={}, faults=twice)
    bare = replace(day, reads={age: read for age in qr.AGES})
    assert bare.refused(900, qr.SPREADS[-1], 0) == {("quarantined", ""): 1}


def test_a_read_with_no_fault_and_no_quote_refuses(measured: qr.Measurement) -> None:
    (day,) = [d for d in measured.days if d.session.day == PLAIN]
    empty = replace(day.widest, quotes={}, faults=())
    bare = replace(day, reads={age: empty for age in qr.AGES})
    assert set(bare.refused(900, qr.SPREADS[-1], 0)) == {("no quote", "GLD"), ("no quote", "USO")}


def test_no_row_and_no_stand_in_refuses(lake: Path, tmp_path: Path) -> None:
    code, out, err = run(lake, tmp_path)
    assert (code, out) == (1, "")
    assert err == (
        f"quote_refusals: no row of quote_kinds.csv covers {PLAIN}, so give --normal-status "
        "for a stand-in\n"
    )


@pytest.mark.parametrize(
    "args",
    [
        ["--instruments"],
        ["--from", "2026-13-01"],
        ["--instruments", "GLD", "GLD"],
        ["--decision"],
        ["--decision", "25:00"],
        ["--decision", "close-x"],
        ["--decision", "10:00:30"],
        ["--decision", "10:00", "10:00"],
        ["--decision", "close-20", "close-020"],
        ["--decision", "10:00", "--decision", "10:00"],
    ],
)
def test_a_bad_argument_prints_one_line(lake: Path, tmp_path: Path, args: list[str]) -> None:
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal", *args)
    assert (code, out) == (1, "") and err.count("\n") == 1 and str(lake) not in err


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (
            ["--from", "2012-04-14", "--through", "2012-04-15"],
            "no session falls from 2012-04-14 to 2012-04-15",
        ),
        (["--from", "20120410"], "argument --from: '20120410' is no date"),
        (
            ["--decision", "25:00"],
            "argument --decision: '25:00' is no time, which is HH:MM or close-N",
        ),
        (["--decision", "10:00", "10:00"], "argument --decision: a time is given twice"),
        (
            ["--decision", "09:00"],
            "a decision at 09:00 on 2012-04-10, outside that session's 13:30 to 20:00 UTC",
        ),
        (
            ["--decision", "16:10"],
            "a decision at 16:10 on 2012-04-10, outside that session's 13:30 to 20:00 UTC",
        ),
        (
            ["--decision", "close-400"],
            "a decision at close−400 on 2012-04-10, outside that session's 13:30 to 20:00 UTC",
        ),
    ],
)
def test_each_refusal_says_why(lake: Path, tmp_path: Path, args: list[str], said: str) -> None:
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal", *args)
    assert (code, out, err) == (1, "", f"quote_refusals: {said}\n")


def test_an_error_names_its_type_and_no_folder(
    lake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise OSError(f"{lake}/manifest.jsonl and /elsewhere/x went missing")

    monkeypatch.setattr(qr, "measure", broken)
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal")
    assert (code, out) == (1, "")
    assert err == "quote_refusals: OSError: <lake>/manifest.jsonl and <path> went missing\n"


def test_a_session_with_no_fault_says_so(lake: Path, tmp_path: Path) -> None:
    code, out, err = run(lake, tmp_path, "--normal-status", "Normal", "--through", str(PLAIN))
    assert (code, err) == (0, "") and "The read gave no fault at any age." in out
    assert "No reason refuses a session at every step." in out
    assert "| Reason | Count |" not in out
    assert "so no session it covers is refused for an unstated kind.\n" in out
    assert "covers the rest" not in out
    assert "What refuses at every step comes next, and the age and spread tables after it" in out


def test_a_run_with_no_quote_lacking_a_size_leaves_that_row_out(lake: Path, tmp_path: Path) -> None:
    # The one session's read is refused, so it gives no quote, and none lacks a size.
    code, out, err = run(
        lake,
        tmp_path,
        "--normal-status",
        "Normal",
        "--from",
        str(UNLISTED),
        "--through",
        str(UNLISTED),
    )
    assert (code, err) == (0, "") and "Counted over the 0 quotes" in out
    assert "| A bid or ask size that is missing | 0 of 0 |" in out
    assert "Either, passing every check" not in out


NOW = DECISION
# One change to a good quote for each reason the judge gives, and its class.
REASONS = [
    ({"max_age": 5}, NOW, "a maximum it cannot be read under"),
    ({}, NOW - SECOND, "now before the decision"),
    ({"bid": Decimal(0)}, NOW, "a side missing or not above zero"),
    ({"bid": Decimal("101")}, NOW, "crossed"),
    ({"ask": Decimal("150")}, NOW, "too wide"),
    ({"realtime": False}, NOW, "not real-time"),
    ({"status": "Halted"}, NOW, "status not normal"),
    ({"price_kind": "unstated"}, NOW, "price kind unstated"),
    ({"bid_at": None}, NOW, "a stamp that is no instant"),
    ({"bid_at": DECISION}, NOW, "a stamp after its capture"),
    ({"captured_at": DECISION + SECOND}, NOW + 2 * SECOND, "captured outside the session"),
    ({}, NOW + MAX_AGE * SECOND, "too old"),
]


@pytest.mark.parametrize(("changes", "now", "reason"), REASONS)
def test_every_reason_of_the_judge_is_classed(changes: dict, now: datetime, reason: str) -> None:
    good = quote("GLD", "100", "100.5", DECISION)
    faults = quote_faults(replace(good, **changes), DECISION, now)
    assert faults and {qr.quote_reason(f) for f in faults} == {reason}


# One fault text of the read's for each class, as data's read words it.
READ_FAULTS = [
    (
        "the manifest lists q/GLD and not q/USO, and a sealed read never opens a segment",
        "partitions not listed",
    ),
    (
        "no capture by 2026-11-02T20:39:45+00:00 holds a row of every instrument: GLD has 5",
        "no capture every instrument shares",
    ),
    ("q/GLD holds no row of the session's equity close", "no row of the equity close"),
    ("q/GLD is quarantined in marketlake", "quarantined"),
    ("GLD has 2 rows captured at 2026-11-02T20:39:01+00:00, in q/GLD", "two rows in one capture"),
    (
        "q/GLD has no row at 2026-11-02T20:39:00+00:00, and 3 snap_ts values in it cannot be read",
        "unreadable snap_ts values",
    ),
    ("q/GLD could not be linked: OSError", "a partition that could not be linked or read"),
    (
        "q/GLD could not be stored or linked in the mirror: OSError",
        "a partition that could not be linked or read",
    ),
    (
        "q/GLD could not be read at 2026-11-02T20:39:00+00:00: ValueError",
        "a partition that could not be linked or read",
    ),
    ("q/GLD holds a row of ticker 'SPY' at 2026-11-02T20:39:00+00:00", "a row of another ticker"),
    (
        "GLD on 2026-11-02 has bid as string, and marketlake publishes double",
        "a column of another type",
    ),
    (
        "GLD on 2026-11-02 has a fetch_end_ts 'x' that is no time",
        "a capture stamp that is no time",
    ),
    (
        "NOPE has no security master row valid on 2026-11-02, so no ticker names it",
        "no one ticker for an instrument",
    ),
    ("GLD has 2 security master rows on 2026-11-02", "no one ticker for an instrument"),
    ("marketlake:quotes has 2 quote-kind rows on 2026-11-02", "no one quote-kind row"),
]


@pytest.mark.parametrize(("fault", "reason"), READ_FAULTS)
def test_every_fault_of_the_read_is_classed(fault: str, reason: str) -> None:
    assert qr.read_reason(fault) == reason


def test_every_class_is_tested_and_an_unknown_reason_is_said() -> None:
    assert {r for _, _, r in REASONS} == {name for name, _ in qr._QUOTE_REASONS}
    assert {r for _, r in READ_FAULTS} == {name for name, _ in qr._READ_REASONS}
    assert qr.quote_reason("something new") == qr.UNCLASSED
    assert qr.read_reason("something new") == "another fault of the read"
    assert InstrumentId("GLD") == GLD


# A full day and the half day after it, for the times a schedule can hold.
FULL, HALF = date(2012, 7, 2), date(2012, 7, 3)
TEN = ExchangeTime(time(10, 0))


def new_york(day: date, hour: int, minute: int) -> datetime:
    return to_utc(day, ExchangeTime(time(hour, minute)), TABLE)


@pytest.fixture
def half_lake(built_lake: Path, tmp_path: Path) -> Path:
    """Rows a minute apart before each time a test reads, and none before any other.

    On the full day the rows before 10:00 start two minutes back, so a quote read
    there is 120 seconds old, where one read at 12:40 or close−20 is 60. The half
    day holds rows only before its own close−20, 12:40 in New York.
    """
    small = lakes.copy_lake(built_lake, tmp_path / "half", kept=())
    for day, befores in (
        (
            FULL,
            [
                (new_york(FULL, 10, 0), range(2, 32)),
                (new_york(FULL, 12, 40), range(1, 31)),
                (at(FULL), range(1, 31)),
            ],
        ),
        (HALF, [(at(HALF), range(1, 31))]),
    ):
        session = TABLE.session(day)
        for t in BOTH:
            made = [r for before, backs in befores for r in rows(t, day, backs, before=before)]
            partition(small, t, *made, close_row(t, session.close), day=day)
    return small


def run_on(lake: Path, first: date, last: date, *times: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = qr.main(
        [
            "--lake",
            str(lake),
            "--instruments",
            *BOTH,
            "--from",
            str(first),
            "--through",
            str(last),
            "--normal-status",
            "Normal",
            *(["--decision", *times] if times else []),
        ],
        kinds=EMPTY,
        clock=Clock(),
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def measure_at(lake: Path, tmp_path: Path, when: object) -> qr.Measurement:
    return qr.measure(
        FolderBucket(lake),
        tmp_path / "mirror",
        [GLD, USO],
        FULL,
        HALF,
        normal_status="Normal",
        clock=Clock(),
        master=load_master(),
        kinds=EMPTY,
        decision=when,  # type: ignore[arg-type]
    )


def test_close_20_given_prints_what_no_time_prints(lake: Path, tmp_path: Path) -> None:
    plain = run(lake, tmp_path, "--normal-status", "Normal")
    given = run(lake, tmp_path, "--normal-status", "Normal", "--decision", "close-20")
    assert plain == given and plain[0] == 0
    assert "each read at close−20 through the sealed read" in plain[1]
    assert "were at close−20, in seconds" in plain[1]


def test_a_morning_time_reads_its_own_minutes(half_lake: Path) -> None:
    code, out, err = run_on(half_lake, FULL, FULL, "10:00")
    assert (code, err) == (0, "")
    assert "1 sessions, each read at 10:00 in New York through the sealed read" in out
    assert "How old each quote and its capture were at 10:00 in New York, in seconds" in out
    # Two minutes old at 10:00, where a read at close−20 would find one a minute old.
    for i in BOTH:
        assert f"| {i} | 1 | 120.000 | 120.000 | 120.000 | 119.000 | 119.000 | 119.000 |" in out
    # The cutoff judges no session at 10:00, so its column is left out.
    assert "Refused at the cutoff" not in out
    assert "At 10:00 in New York it judges none, so the table leaves its column out." in out
    assert "| 120 | 1 of 1, 1 for age: too old, GLD 1, USO 1 | 1 of 1, 1 for age:" in out
    assert "| 150 | 0 of 1 | 1 of 1, 1 for age: too old, GLD 1, USO 1 |" in out
    assert "| 180 | 0 of 1 | 0 of 1 |" in out


def test_a_half_day_skips_a_time_past_its_close_and_moves_close_20(
    half_lake: Path, tmp_path: Path
) -> None:
    late = measure_at(half_lake, tmp_path, ExchangeTime(time(15, 40)))
    assert [d.session.day for d in late.days] == [FULL] and late.skipped == (HALF,)
    moved = measure_at(half_lake, tmp_path, BeforeClose(20))
    assert [d.decision for d in moved.days] == [
        new_york(FULL, 15, 40),
        new_york(HALF, 12, 40),
    ]
    assert moved.skipped == () and all(d.at_cutoff for d in moved.days)
    shown = qr.render(late)
    assert (
        "1 of the 2 sessions closed early, at or before a decision at 15:40 in New York, so the "
        "read "
        f"leaves out {HALF}."
    ) in shown


def test_the_cutoff_judges_only_a_session_from_its_close_20(
    half_lake: Path, tmp_path: Path
) -> None:
    m = measure_at(half_lake, tmp_path, ExchangeTime(time(12, 40)))
    # 12:40 is the half day's close−20, and three hours before the full day's.
    assert [(d.session.day, d.at_cutoff) for d in m.days] == [(FULL, False), (HALF, True)]
    assert m.judged(2) == (m.days[1],) and m.judged(0) == m.days == m.judged(1)
    shown = qr.render(m)
    assert (
        "Its column counts out of those 1 of the 2 sessions, for which the bound is 95.0%." in shown
    )
    # Eight minutes past a quote a minute old, at the cutoff, on the half day alone.
    assert "| 300 | 0 of 2 | 0 of 2 | 1 of 1, 1 for age: too old, GLD 1, USO 1 |" in shown
    assert "| 600 | 0 of 2 | 0 of 2 | 0 of 1 |" in shown


def test_several_times_print_a_row_each_then_a_section_each(half_lake: Path) -> None:
    code, out, err = run_on(half_lake, FULL, HALF, "15:40", "close-20")
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0] == (
        "## Quote refusals of GLD and USO, 2012-07-02 to 2012-07-03, at 2 decision times, "
        "exploratory"
    )
    # A quote a minute old passes from 75 seconds at the decision and 105 at the send, and a
    # cent on 39 is about 0.000256 of the midpoint.
    assert "| 15:40 | 1 | 1 | 0 of 1 | 0 of 1 | 75 | 105 | 0.0005 | 0.0005 |" in lines
    assert "| close−20 | 2 | 0 | 0 of 2 | 0 of 2 | 75 | 105 | 0.0005 | 0.0005 |" in lines
    for when in ("15:40", "close−20"):
        assert (
            f"## Quote refusals of GLD and USO, 2012-07-02 to 2012-07-03, at {when}, exploratory"
        ) in lines
    tables = [line for line in lines if line.startswith("**Table:**")]
    # The summary, and four in each section, since nothing refuses at every step and the read
    # gives no fault.
    assert len(tables) == 9 and all(line.endswith("exploratory") for line in tables)
    # Each section carries its own count and bound: one session allows 95%, two 77.7%.
    assert "1 sessions is a short record" in out and "as high as 95.0%" in out
    assert "2 sessions is a short record" in out and "as high as 77.7%" in out
    assert (
        "Each step holds only for the sessions read at the times run, and it is fitted to "
        "them. A limit above the one a strategy writes lets quotes up to that age or spread "
        "through at every decision."
    ) in lines[2]


def test_a_time_every_session_skips_reads_none(half_lake: Path) -> None:
    code, out, err = run_on(half_lake, HALF, HALF, "15:40", "close-20")
    assert (code, err) == (0, "")
    assert "| 15:40 | 0 | 1 |" + " no session read |" * 6 in out
    assert (
        "No session is read at 15:40 in New York, because every session from 2012-07-03 to "
        "2012-07-03 closed early, at or before it."
    ) in out


def test_a_wrong_time_stops_the_run_before_any_read(
    lake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unread(*args: object, **kwargs: object) -> None:
        raise AssertionError("read before every time was placed")

    monkeypatch.setattr(qr, "measure", unread)
    code, out, err = run(
        lake, tmp_path, "--normal-status", "Normal", "--decision", "10:00", "16:10"
    )
    assert (code, out) == (1, "")
    assert err.startswith("quote_refusals: a decision at 16:10 on 2012-04-10, outside")


@pytest.mark.parametrize(
    "when",
    [
        TEN,
        ExchangeTime(time(13, 0)),
        ExchangeTime(time(13, 20)),
        ExchangeTime(time(15, 40)),
        ExchangeTime(time(16, 0)),
        BeforeClose(20),
        BeforeClose(0),
    ],
)
def test_the_command_places_a_time_as_a_plan_does(when: object) -> None:
    first, last = date(2012, 6, 29), date(2012, 7, 5)
    at_, skipped = qr.placed(TABLE, first, last, when)  # type: ignore[arg-type]
    plan = build_plan(
        deployment="paper",
        mode=Mode.BACKTEST,
        release="r1",
        schedules={"s": [when]},  # type: ignore[list-item]
        first=first,
        last=last,
        table=TABLE,
    ).plan
    assert sorted(at_.values()) == [d.at for d in plan.decisions]
    # 13:00 is the half day's close and 13:20 is past it, so both skip it, while
    # close−0 moves with the close and decides there.
    late = when in (
        ExchangeTime(time(13, 0)),
        ExchangeTime(time(13, 20)),
        ExchangeTime(time(15, 40)),
        ExchangeTime(time(16, 0)),
    )
    assert skipped == ((HALF,) if late else ())


def test_a_time_outside_a_session_halts_as_a_plan_does() -> None:
    with pytest.raises(Halt) as raised:
        qr.placed(TABLE, FULL, HALF, ExchangeTime(time(9, 0)))
    assert raised.value.reason == (
        "a decision at 09:00 on 2012-07-02, outside that session's 13:30 to 20:00 UTC"
    )


@pytest.mark.parametrize(
    ("when", "judged"),
    [
        (BeforeClose(13), [FULL, HALF]),
        # The send, 30 seconds after the decision, falls past the cutoff.
        (BeforeClose(12), []),
        (BeforeClose(11), []),
        # 13:00 judges neither: it falls before the full day's close−20, and the half day,
        # whose close it is, is skipped, as test_the_command_places_a_time_as_a_plan_does holds.
        (ExchangeTime(time(13, 0)), []),
        # The half day's close stated from the close, eight minutes past its cutoff.
        (BeforeClose(0), []),
    ],
)
def test_the_cutoff_judges_no_session_past_it(
    half_lake: Path, tmp_path: Path, when: object, judged: list[date]
) -> None:
    m = measure_at(half_lake, tmp_path, when)
    assert [d.session.day for d in m.judged(2)] == judged


def test_the_option_given_twice_keeps_every_time() -> None:
    given = qr._arguments(
        ["--lake", "x", "--instruments", "GLD", "--from", "2012-04-10", "--through", "2012-04-10"]
        + ["--decision", "10:00", "--decision", "close-20"]
    )
    assert given.decision == [TEN, BeforeClose(20)]


def aged(day: qr.Day, seconds: int) -> qr.Day:
    """The day with each quote stamped `seconds` before its decision, at every age."""

    def old(read: object) -> object:
        quotes = {
            i: replace(
                q,
                bid_at=day.decision - seconds * SECOND,
                ask_at=day.decision - seconds * SECOND,
                captured_at=day.decision - (seconds - 1) * SECOND,
            )
            for i, q in read.quotes.items()  # type: ignore[attr-defined]
        }
        return replace(read, quotes=quotes)  # type: ignore[type-var]

    return replace(day, reads={age: old(r) for age, r in day.reads.items()})  # type: ignore[misc]


def test_the_summary_row_reads_past_the_floor(measured: qr.Measurement) -> None:
    # Three sessions refuse at every step, so a step is narrowest once it refuses none of the
    # other two: UNSHARED's quote eight minutes old passes from 600 seconds.
    assert (
        qr._row(measured) == "| close−20 | 5 | 0 | 3 of 5 | 3 of 5 | 600 | 600 | 0.0005 | 0.0005 |"
    )


def test_the_summary_row_counts_the_send_on_its_own(measured: qr.Measurement) -> None:
    # Quotes 880 seconds old pass the widest age at the decision and fail it 30 seconds later,
    # so at the send that session joins the floor and 600 seconds adds no other.
    days = tuple(aged(d, 880) if d.session.day == PLAIN else d for d in measured.days)
    row = qr._row(replace(measured, days=days))
    assert row == "| close−20 | 5 | 0 | 3 of 5 | 4 of 5 | 900 | 600 | 0.0005 | 0.0005 |"


def test_a_step_wider_than_one_that_refuses_more_is_not_narrowest(
    measured: qr.Measurement,
) -> None:
    # PLAIN refuses at 600 seconds alone. Without UNSHARED, which refuses below 600, every step
    # from 75 to 300 refuses only the floor, yet 900 is the narrowest step past the gap.
    days = []
    for d in measured.days:
        if d.session.day == UNSHARED:
            continue
        if d.session.day == PLAIN:
            broken = replace(
                d.reads[600], quotes={}, faults=("q/GLD is quarantined in marketlake",)
            )
            d = replace(d, reads={**d.reads, 600: broken})
        days.append(d)
    row = qr._row(replace(measured, days=tuple(days)))
    assert row.split(" | ")[5:7] == ["900", "900"]


def test_a_step_that_lifts_a_floor_session_is_still_narrowest(measured: qr.Measurement) -> None:
    # PLAIN refuses at 900 seconds alone, so it joins the floor, and every narrower step passes
    # it. Refusing fewer than the floor is no refusal past it, so the age still narrows to 600,
    # where UNSHARED's quote eight minutes old first passes.
    days = []
    for d in measured.days:
        if d.session.day == PLAIN:
            broken = replace(
                d.reads[900], quotes={}, faults=("q/GLD is quarantined in marketlake",)
            )
            d = replace(d, reads={**d.reads, 900: broken})
        days.append(d)
    row = qr._row(replace(measured, days=tuple(days)))
    assert row.split(" | ")[3:7] == ["4 of 5", "4 of 5", "600", "600"]
