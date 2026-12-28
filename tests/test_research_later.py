"""The command that runs the one test on later years, for #922, over made-up prices alone.

`tests/support/later.py` holds the made-up window. No test here reads a price of the window
the command is for, or the file its run will save. Tests 1 to 6 are the issue's.
"""

from __future__ import annotations

import io
import json
import logging
import math
import re
import stat
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from research.chan_bollinger import engine, later, later_figures, sample
from research.chan_bollinger.runs import STRATEGY
from research.chan_bollinger.tables import load as entry_1

from ithildinruntime.core import (
    BlobMissing,
    Bucket,
    BucketObject,
    CostKind,
    CostSchedule,
    InstrumentId,
    StoreUnavailable,
    load_sessions,
    sharpe_ratio,
)
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.data import spikes
from ithildinruntime.data.mirror import MANIFEST
from tests.support import held_out
from tests.support import later as rehearsing
from tests.support import made_lake as made
from tests.support import splits as recorded
from tests.support.later import GLD, SHOCK, SHORT, SPLIT, USO, Rehearsal
from tests.support.spreads import bar

pytestmark = pytest.mark.xdist_group("later")


@pytest.fixture(scope="module")
def ran(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Rehearsal, str]]:
    """The command run once over the made-up window, and what it printed. No test changes it."""
    asked = rehearsing.short(tmp_path_factory.mktemp("later"))
    code, out, err = asked.run()
    assert (code, err) == (0, "")
    yield asked, out


@pytest.fixture
def fresh(ran: tuple[Rehearsal, str], tmp_path: Path) -> Rehearsal:
    """A checkout and a store of the test's own, over the lake the module built."""
    asked, _ = ran
    first, last, _ = asked.span
    sha = {
        leg: re.search(rf"{leg} = .*sha256 = \"(\w+)\"", asked.list_bytes().decode()).group(1)
        for leg in ("GLD", "USO")
    }
    return Rehearsal(tmp_path / "fresh", asked.lake, first, last, sha, **asked.given)


def refused(asked: Rehearsal, *argv: str, **changes: object) -> str:
    """What the command says as it refuses, once it has read no price and stored no load."""
    code, out, err = asked.run(*argv, **changes)
    assert (code, out) == (1, "")
    assert asked.prices_read == [] and asked.keys() == []
    return err


# Test 1. A written test that is merged, and a record before a price


def test_1_a_run_whose_written_test_is_not_merged_reads_no_price(fresh: Rehearsal) -> None:
    del fresh.github.changed[later.TEST]
    assert "no written test is merged" in refused(fresh)


def test_1_a_run_the_store_cannot_record_reads_no_price(fresh: Rehearsal) -> None:
    class Shut:
        def list(self, prefix: str, after: str | None) -> list[str]:
            raise StoreUnavailable(prefix, "no answer")

    assert "the bucket did not answer" in refused(fresh, store=Shut())


def test_1_the_record_is_stored_before_the_first_price_is_read(ran) -> None:
    asked, out = ran
    assert asked.keys() == ["ithildin-runtime/held-out/loads/000001.json"]
    assert out.startswith("load 1 is recorded, and the run begins\n")
    assert asked.prices_read


# Test 2. The code path is the merged one


@pytest.mark.parametrize(
    ("was", "now"),
    [
        ("lookback = 60", "lookback = 61"),
        ("per_dollar", "per_dollar # a comment alone still moves the file\nper_dollar"),
    ],
)
def test_2_a_file_changed_and_not_committed_refuses(fresh: Rehearsal, was: str, now: str) -> None:
    path = fresh.checkout / rehearsing.STRATEGY_PATH
    path.write_text(path.read_text().replace(was, now, 1))
    assert refused(fresh)


@pytest.mark.parametrize("changed", [rehearsing.STRATEGY_PATH, "uv.lock", "src/any.py"])
def test_2_a_file_merged_after_the_written_test_refuses(fresh: Rehearsal, changed: str) -> None:
    held = fresh.checkout / changed
    fresh.write(changed, (held.read_text() if held.exists() else "") + "# a change\n")
    fresh.merge()
    assert "the commit of main that last changed" in refused(fresh)


def test_2_a_dated_line_in_the_written_test_names_the_mended_commit(fresh: Rehearsal) -> None:
    fresh.write("src/any.py", "# a mend\n")
    fresh.write(later.TEST, "# The written test\n\n2027-01-05: the code was mended.\n")
    fresh.merge()
    assert fresh.github.last_change(later.TEST) == fresh.github.head


def test_2_the_code_and_the_checkout_hold_one_strategy(fresh: Rehearsal) -> None:
    held = (fresh.checkout / rehearsing.STRATEGY_PATH).read_text()
    fresh.write(rehearsing.STRATEGY_PATH, held.replace("lookback = 60", "lookback = 61"))
    fresh.write(later.TEST, "# The written test, changed beside it\n")
    fresh.merge()
    assert "is not the one this code was loaded with" in refused(fresh)


# Test 3. USO's cost per share on each side of its split


def rates(schedule: CostSchedule, leg: InstrumentId) -> list[tuple[Decimal, Decimal, Decimal]]:
    return [(t.fixed, t.per_share, t.per_dollar) for t in schedule.terms[leg]]


def test_3_each_rate_per_share_counts_eight_times_before_the_tracked_split() -> None:
    stated = LinearCostModel(STRATEGY).stated()
    days = made.days(later.FIRST, later.LAST)
    as_of = {GLD: later.LAST, USO: later.LAST}
    record = later_figures.split_record()
    before, after = later_figures.schedules(stated, record, as_of, days)
    assert list(after) == [date(2020, 4, 29)]
    assert after[date(2020, 4, 29)] == stated
    assert rates(before, GLD) == rates(stated, GLD)
    assert rates(before, USO) == [(f, s * 8, d) for f, s, d in rates(stated, USO)]
    assert any(share for _, share, _ in rates(stated, USO))
    # Chan's file ends before the split, so it is adjusted for none and is charged as stated.
    early = {GLD: date(2012, 4, 10), USO: date(2012, 4, 10)}
    assert later_figures.schedules(stated, record, early, days) == (stated, {})
    # A split on the last session changes that session's costs, and none after it.
    until = [day for day in days if day <= date(2020, 4, 29)]
    assert later_figures.schedules(stated, record, as_of, until) == (before, after)
    assert later_figures.schedules(stated, record, as_of, until[:-1]) == (before, {})


def test_3_a_position_held_across_the_split_is_charged_on_both_sides(ran) -> None:
    asked, out = ran
    saved = later.read(asked.saved().read_bytes())
    split_run, _ = later_figures.run_of(saved, rehearsing.short_record())
    plain_run, _ = later_figures.run_of(saved, recorded.all_covered(["GLD", "USO"]))
    stated = LinearCostModel(STRATEGY).stated()
    more, table, held = {}, load_sessions(), Decimal(0)
    closes = {day.session: day.closes[USO] for day in saved.closes}
    heavy, _ = later_figures.schedules(stated, rehearsing.short_record(), saved.as_of, SHORT[59:])
    for day in saved.sessions:
        if day >= SPLIT:
            break
        fills = [f for f in saved.fills if f.instrument == USO and table.opened_by(f.at).day == day]
        extra = sum(
            (heavy.estimate(USO, f.qty, f.price) - stated.estimate(USO, f.qty, f.price))
            for f in fills
        )
        held += sum(f.qty for f in fills)
        more[day] = extra
    assert held, "the position is held as the split comes in"
    paid = float(split_run.cost.sum() - plain_run.cost.sum())
    assert paid == pytest.approx(float(sum(more.values())), abs=1e-6)
    assert paid > 0 and closes[SPLIT] > 0
    assert rehearsing.figures_of(out)["cost_a_year"] == pytest.approx(
        float(split_run.cost.mean()) * 252 / later_figures.GROSS
    )


# Test 5. The rehearsal, end to end


def test_5_the_rehearsal_meets_each_event_and_reports_it(ran) -> None:
    asked, out = ran
    figures = rehearsing.figures_of(out)
    saved = later.read(asked.saved().read_bytes())
    met = [(e.session, e.kind) for e in saved.events]
    assert met[0] == (SHOCK, engine.STOP)
    assert [kind for _, kind in met[1:]] == [engine.UNDECIDED] * 3
    assert figures["decisions"] == {
        "made": 58,
        "needed": 59,
        "not_made": {engine.STOP: 1, engine.UNDECIDED: 3},
        "limit_cut": 0,
        "read_a_flag": 9,
    }
    assert figures["verdict"] == "neither"
    assert (figures["positions"], figures["open_at_the_end"]) == (3, 0)
    assert figures["label"] == "exploratory and in-sample"
    # Every table carries the label.
    titles = [line for line in out.splitlines() if line.startswith("**Table:**")]
    assert len(titles) == 5 and all(later_figures.LABEL in title for title in titles)
    assert [day.session for day in saved.closes] == SHORT
    sha = later.sha256_of(asked.saved().read_bytes())
    assert f"the result is saved in the work folder as 000001.json, at SHA-256 {sha}\n" in out
    assert f"the bucket holds the result, at SHA-256 {sha}\n" in out
    assert figures["saved"]["sha256"] == sha
    # The record stays in the bucket for good, so it says who loaded and from which commit.
    record = json.loads(asked.store.get(saved.load))
    assert (record["by"], record["repeats"], record["reason"]) == (rehearsing.BY, None, None)
    assert record["commit"] == saved.commit == asked.github.head


def test_5_the_saved_file_gives_the_same_report_with_the_lake_gone(ran, monkeypatch) -> None:
    asked, out = ran
    monkeypatch.setattr(later.step, "load", None)
    code, again, err = asked.again(asked.saved())
    assert (code, err) == (0, "")
    assert again.split("\n", 1)[1] == out.split("\n", 3)[3]


def test_5_the_file_is_sent_again_where_the_bucket_did_not_answer(fresh: Rehearsal, ran) -> None:
    """The bucket shuts as the result is sent, no figure prints, and the file goes later."""
    asked, out = ran
    held = asked.saved().read_bytes()
    saved = later.read(held)
    path = fresh.root / "000001.json"
    path.write_bytes(held)
    path.with_suffix(".sha256").write_text(later.sha256_of(held))
    fresh.store.create(saved.load, asked.store.get(saved.load), saved.load_sha256)

    class Shut:
        def get(self, key: str) -> bytes:
            return fresh.store.get(key)

        def list(self, prefix: str, after: str | None) -> list[str]:
            return list(fresh.store.list(prefix, after))

        def create(self, key: str, data: bytes, sha256: str) -> str:
            raise StoreUnavailable(key, "no answer")

    code, said, err = fresh.again(path, store=Shut())
    assert (code, said) == (1, "") and "the bucket did not answer" in err
    code, said, _ = fresh.again(path)
    # The two checkouts are at commits of their own.
    figures, first = rehearsing.figures_of(said), rehearsing.figures_of(out)
    assert figures.pop("worked_out") != first.pop("worked_out")
    assert code == 0 and figures == first
    # One fetched back from the bucket has no hash beside it, and needs none.
    path.with_suffix(".sha256").unlink()
    assert fresh.again(path)[0] == 0
    # Another result never takes the place of the first.
    path.write_bytes(held.replace(b'"reads":0', b'"reads":1'))
    code, said, err = fresh.again(path)
    assert (code, said) == (1, "") and "holds another result" in err


def test_5_nothing_is_loaded_again_once_a_result_is_saved(ran) -> None:
    asked, _ = ran
    # The folder named holds no result, as one a person emptied would not.
    (asked.root / "emptied").mkdir()
    (asked.root / "emptied" / "load-000001").touch()
    given = ("--repeats", "1", "--reason", "again", "--after", str(asked.root / "emptied"))
    code, out, err = asked.run(*given, work="second")
    assert (code, out) == (1, "") and "nothing is loaded again" in err
    assert len(asked.keys()) == 1


def test_5_the_ratio_is_worked_out_after_cost(ran) -> None:
    asked, out = ran
    figures = rehearsing.figures_of(out)
    run, _ = later_figures.run_of(later.read(asked.saved().read_bytes()), rehearsing.short_record())
    net = [float(day.net) for day in run.result.days]
    mean = sum(net) / len(net)
    spread = math.sqrt(sum((x - mean) ** 2 for x in net) / (len(net) - 1))
    assert figures["edge"] == pytest.approx(mean / spread * math.sqrt(252))
    assert figures["edge"] != pytest.approx(figures["before_cost"], abs=1e-3)


def test_5_the_reports_figures_on_positions_worked_by_hand() -> None:
    """Seven positions that made 40 dollars in all, the last one still open."""
    net = [60, -10, -20, 30, -40, 10, 10]
    closed = [date(2010, 6, n + 1) for n in range(6)] + [None]
    positions = [
        SimpleNamespace(net=Decimal(n), closed=on) for n, on in zip(net, closed, strict=True)
    ]
    found = later_figures._positions(SimpleNamespace(result=SimpleNamespace(positions=positions)))
    g = later_figures.GROSS
    assert (found["positions"], found["open_at_the_end"], found["won"]) == (7, 1, 4)
    assert found["average_win"] == pytest.approx(110 / 4 / g)
    assert found["average_loss"] == pytest.approx(-70 / 3 / g)
    # 60, 30, 10, 10 and the smallest loss, over the 40.
    assert found["best_five"] == pytest.approx(100 / 40)
    assert found["longest_losing_streak"] == 2
    # A run that lost has no profit to share, and a position still open has lost nothing yet.
    lost = SimpleNamespace(result=SimpleNamespace(positions=[positions[1], positions[4]]))
    still = SimpleNamespace(net=Decimal(-5), closed=None)
    lost.result.positions.append(still)
    found = later_figures._positions(lost)
    assert (found["best_five"], found["longest_losing_streak"]) == (None, 2)
    assert later_figures._longest([True, False, True, True, True, False]) == 3
    assert later_figures._longest([]) == 0


def test_5_every_figure_of_the_report_is_the_saved_runs_own(ran) -> None:
    """Each is worked out again here from the closes, the fills and each session's result."""
    saved, record = later.read(ran[0].saved().read_bytes()), rehearsing.short_record()
    run, _ = later_figures.run_of(saved, record)
    first, second, third, fourth = saved.sessions[:4]
    kinds = ((first, engine.CUT), (second, engine.GATE), (third, engine.GATE))
    # One session that both an unanswered model and the stop marked is counted under the stop.
    both = ((fourth, engine.UNDECIDED), (fourth, engine.STOP))
    flag = engine.Flagged(USO, second, spikes.MOVE, "close", Decimal(1), Decimal(2), (second,))
    saved = replace(
        saved,
        loads=1,
        reads=2,
        settings=("lookback",),
        events=tuple(engine.Event(day, kind, "") for day, kind in (*kinds, *both)),
        flagged=(flag, replace(flag, rule=spikes.BELOW_LOW, read_on=(second, third))),
    )
    figures = later_figures.work_out(saved, "a hash", {"commit": "a commit"}, record)
    g, days = later_figures.GROSS, len(run.sessions)
    net = [float(day.net) for day in run.result.days]
    before = [float(day.before_cost) for day in run.result.days]
    total, high, falls = 0.0, 0.0, []
    for made_that_day in net:
        total += made_that_day
        high = max(high, total)
        falls.append(high - total)
    below = "".join("x" if fall > 1e-9 else " " for fall in falls).split()
    closes = {day.session: day.closes for day in saved.closes}
    everyday, exposure, change = sorted(closes), {}, {}
    for leg in (GLD, USO):
        held, worth, moved = 0.0, 0.0, 0.0
        for day in run.sessions:
            yesterday = closes[everyday[everyday.index(day) - 1]][leg]
            moved += float(closes[day][leg] / yesterday) - 1
            held += sum(
                float(f.qty)
                for f in saved.fills
                if f.instrument == leg and load_sessions().opened_by(f.at).day == day
            )
            worth += held * float(closes[day][leg])
        exposure[leg], change[leg] = worth / days / g, moved / days
    gross = later_figures.G
    expected = {
        "label": "exploratory and in-sample",
        "worked_out": {"commit": "a commit"},
        "earlier": {"loads": 1, "reads": 2, "settings": ["lookback"]},
        "first": SHORT[59].isoformat(),
        "last": SHORT[-1].isoformat(),
        "sessions": days,
        # Three missed leaves the 59 a pass or a fail needs, and the ratio is under the bar.
        "verdict": "fail",
        "bar": 0.4,
        "level": 0.05,
        "last_bar": False,
        "edge": pytest.approx(sharpe_ratio(net, gross).ratio),
        "standard_error": pytest.approx(sharpe_ratio(net, gross).standard_error),
        "before_cost": pytest.approx(sharpe_ratio(before, gross).ratio),
        "a_year": pytest.approx(sum(net) / days * 252 / g),
        "cost_a_year": pytest.approx((sum(before) - sum(net)) / days * 252 / g),
        "deepest_fall": pytest.approx(max(falls) / g),
        "longest_below_a_high": max(map(len, below)),
        "exposure": pytest.approx(exposure),
        "daily_change": pytest.approx(change),
        "decisions": {
            "made": days - 3,
            "needed": math.ceil(0.95 * days),
            "not_made": {engine.GATE: 2, engine.STOP: 1},
            "limit_cut": 1,
            "read_a_flag": 2,
        },
        "saved": {
            "sha256": "a hash",
            "load": saved.load,
            "load_sha256": saved.load_sha256,
            "commit": saved.commit,
            "config_hash": STRATEGY.config_hash,
            "seed": later_figures.SEED,
            "runs": later_figures.RUNS,
        },
    }
    # A test of its own holds what each of these three works out.
    expected |= later_figures._positions(run) | later_figures._intervals(run)
    expected["gap_too_low"] = later_figures._gap_too_low(saved, record)
    # The next tests hold what a flag reads as.
    assert {key: figures[key] for key in figures if key != "flags"} == expected


def test_5_the_report_reads_the_committed_record_of_splits_where_none_is_given(
    ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real run gives none, and by then its result is saved."""
    saved = later.read(ran[0].saved().read_bytes())
    asked: list[int] = []
    monkeypatch.setattr(
        later_figures, "split_record", lambda: asked.append(1) or rehearsing.short_record()
    )
    later_figures.work_out(saved, "", {})
    assert asked == [1]


def test_5_the_report_prints_each_figure_on_the_row_that_names_it() -> None:
    share = {"GLD": -0.011, "USO": 0.012}
    figures = {
        **{"label": "made up", "first": "2010-01-04", "last": "2010-12-31", "sessions": 2000},
        **{"verdict": "pass", "bar": 0.4, "last_bar": False, "edge": 0.51, "before_cost": 0.62},
        **{"earlier": {"loads": 3, "reads": 4, "settings": ["a", "b", "c", "d", "e"]}},
        **{"standard_error": 0.23, "interval": [-0.12, 1.34], "a_year": 0.021},
        **{"a_year_interval": [-0.032, 0.043], "cost_a_year": 0.054, "deepest_fall": 0.065},
        **{"longest_below_a_high": 1076, "positions": 87, "open_at_the_end": 1, "won": 45},
        **{"average_win": 0.0123, "average_loss": -0.0145, "best_five": 0.67},
        **{"longest_losing_streak": 8, "exposure": share, "flags": []},
        "daily_change": {"GLD": 0.00013, "USO": -0.00024},
        "decisions": {
            **{"made": 1990, "needed": 1900, "not_made": {"a halt": 7, "a stop": 3}},
            **{"limit_cut": 9, "read_a_flag": 11},
        },
        "gap_too_low": {"GLD": 1200, "USO": 1300},
    }
    rows = {
        key: [tuple(row.strip("| ").split(" | ")) for row in said.splitlines()[4:]]
        for key, said in later_figures.tables(figures).items()
    }
    assert rows["verdict"] == [
        ("Outcome", "Pass"),
        ("Sharpe ratio after cost", "0.51"),
        ("Bar", "0.40"),
        ("Decisions made", "1,990 of 2,000"),
        ("Decisions a pass needs", "1,900"),
        ("Earlier loads of these years", "3"),
        ("Earlier reads listed", "4"),
        ("Settings that came from one", "5"),
    ]
    assert rows["result"] == [
        ("Standard error of the ratio", "0.23"),
        ("90 percent interval of the ratio", "−0.12 to 1.34"),
        ("Sharpe ratio before cost", "0.62"),
        ("Net result a year, of G", "2.1%"),
        ("90 percent interval of that", "−3.2% to 4.3%"),
        ("Costs a year, of G", "5.4%"),
        ("Deepest fall, of G", "6.5%"),
        ("Longest time below an earlier high", "1,076 sessions"),
        ("Positions", "87"),
        ("Positions open as the span ends", "1"),
        ("Positions that won", "45"),
        ("Average win, of G", "1.23%"),
        ("Average loss, of G", "−1.45%"),
        ("Best five, of the whole profit", "67%"),
        ("Longest losing streak", "8 positions"),
    ]
    assert rows["legs"] == [("GLD", "−1.1%", "0.013%"), ("USO", "1.2%", "−0.024%")]
    assert rows["decisions"] == [
        ("Not made: a halt", "7"),
        ("Not made: a stop", "3"),
        ("Made, on a target a limit cut", "9"),
        ("Read a price flagged for its move or for a close below the low", "11"),
        ("Had a GLD spread that cost more than was charged", "1,200"),
        ("Had a USO spread that cost more than was charged", "1,300"),
    ]
    assert rows["flags"] == [("none",) * 5]
    flag = ("2010-06-03", "USO", "a rule, close", 60, "a fill")
    assert (
        "| 2010-06-03 | USO | a rule, close | 60 | a fill |"
        in (later_figures.tables({**figures, "flags": [flag]})["flags"])
    )
    assert "2010-01-04 to 2010-12-31" in later_figures.tables(figures)["verdict"].splitlines()[0]
    absent = ("interval", "a_year_interval", "average_win", "average_loss", "best_five")
    empty = later_figures.tables({**figures, **dict.fromkeys(absent)})["result"].splitlines()
    assert sum(row.endswith("| none |") for row in empty) == len(absent)
    for verdict, outcome in (("fail", "Fail"), ("neither", "Neither, because too few were made")):
        said = later_figures.tables({**figures, "verdict": verdict})["verdict"]
        assert f"| Outcome | {outcome} |" in said


def test_5_an_interval_leaves_a_twentieth_of_the_draws_on_each_side(ran) -> None:
    asked, _ = ran
    run, _ = later_figures.run_of(later.read(asked.saved().read_bytes()), rehearsing.short_record())
    intervals = later_figures._intervals(run)
    low, high = intervals["interval"]
    drawn = later_figures.join(
        later_figures.cut(run), later_figures.RUNS, later_figures.SEED, sessions=len(run.sessions)
    )
    found = later_figures.measure(drawn.results)
    # Few positions give few distinct draws, so many can equal an end.
    assert (found < low).mean() <= 0.05 <= (found <= low).mean()
    assert (found > high).mean() <= 0.05 <= (found >= high).mean()
    low, high = intervals["a_year_interval"]
    found = drawn.results.mean(axis=1) * 252 / later_figures.GROSS
    assert (found < low - 1e-12).mean() <= 0.05 <= (found <= low + 1e-12).mean()
    assert (found > high + 1e-12).mean() <= 0.05 <= (found >= high - 1e-12).mean()


def test_5_the_report_names_each_flag_and_the_code_that_worked_it_out(ran) -> None:
    asked, out = ran
    figures = rehearsing.figures_of(out)
    ((day, leg, rule, read, used),) = figures["flags"]
    assert (day, leg, rule) == (SHOCK.isoformat(), "USO", f"{spikes.MOVE}, close")
    # The position was held into the session, and the stop it fired refused that day's orders.
    # The bent closes that follow are large moves too, after which it is no longer flagged.
    assert (read, used) == (9, "the position's value")
    # A price is the vendor's, so the saved file keeps it and the report does not.
    (flag,) = later.read(asked.saved().read_bytes()).flagged
    assert flag.price == rehearsing.short_closes()["USO"][SHOCK]
    assert str(flag.price) not in out and str(flag.against) not in out
    assert figures["worked_out"] == {"commit": asked.github.head, "uncommitted": False}


def test_5_a_flagged_close_a_fill_and_a_position_both_used_names_both(ran) -> None:
    saved = later.read(ran[0].saved().read_bytes())
    run, _ = later_figures.run_of(saved, rehearsing.short_record())
    held = {d: d_ for d, d_ in zip(run.sessions, run.dollars, strict=True) if all(d_)}
    day = next(d for f in saved.fills if (d := load_sessions().opened_by(f.at).day) in held)
    (flag,) = saved.flagged
    saved = replace(saved, flagged=(replace(flag, leg=GLD, session=day),))
    ((*_, used),) = later_figures._flags(saved, run)
    assert used == "a fill and the position's value"
    # A run is valued and filled at closes, so another price was used only where the whole bar is
    # in doubt. The rows come in the order of their sessions.
    opened = replace(saved.flagged[0], field="open")
    later_one = replace(opened, session=saved.sessions[-1])
    whole_bar = replace(opened, rule=spikes.CONTRADICT)
    rows = later_figures._flags(replace(saved, flagged=(opened, later_one, whole_bar)), run)
    assert [row[0] for row in rows] == sorted(row[0] for row in rows)
    named = {row[2]: row[-1] for row in rows if row[0] == day.isoformat()}
    assert named == {
        f"{spikes.MOVE}, open": "neither",
        f"{spikes.CONTRADICT}, open": "a fill and the position's value",
    }


def test_5_a_run_that_never_traded_has_no_interval(ran) -> None:
    run, _ = later_figures.run_of(
        later.read(ran[0].saved().read_bytes()), rehearsing.short_record()
    )
    idle = replace(run, result=run.result._replace(positions=()))
    assert later_figures._intervals(idle) == {"interval": None, "a_year_interval": None}


def test_5_a_run_whose_only_position_is_open_has_no_interval(ran) -> None:
    saved = later.read(ran[0].saved().read_bytes())
    entry = load_sessions().opened_by(saved.fills[0].at)
    fills = tuple(f for f in saved.fills if load_sessions().opened_by(f.at) == entry)
    held = {f.instrument: f.qty for f in fills}
    assert set(held) == {GLD, USO} and len(fills) == 2
    run, _ = later_figures.run_of(replace(saved, fills=fills, held=held), rehearsing.short_record())
    assert [p.closed for p in run.result.positions] == [None]
    assert later_figures._intervals(run) == {"interval": None, "a_year_interval": None}


@pytest.mark.parametrize(
    ("times", "day", "counted"),
    [
        # Half a cent on eight real shares is 0.04, against 0.00014 of the file's price.
        ("285", SPLIT, False),
        ("36", SPLIT, False),
        ("35", SPLIT, True),
        ("286", SHORT[80], False),
        ("285", SHORT[80], True),
        # The first decision is on the sixtieth session.
        ("285", SHORT[59], True),
        ("285", SHORT[58], False),
    ],
)
def test_the_gap_is_counted_as_too_low_under_a_half_cent_a_share(
    ran, times: str, day: date, counted: bool
) -> None:
    saved = later.read(ran[0].saved().read_bytes())
    closes = {GLD: Decimal(1000), USO: Decimal(times)}
    saved = replace(saved, closes=(later.DayCloses(day, closes),))
    found = later_figures._gap_too_low(saved, rehearsing.short_record())
    assert found == {"GLD": 0, "USO": int(counted)}


def test_every_session_with_too_low_a_gap_is_counted(ran) -> None:
    saved = later.read(ran[0].saved().read_bytes())
    closes = {GLD: Decimal(1000), USO: Decimal(1)}
    saved = replace(saved, closes=tuple(later.DayCloses(day, closes) for day in SHORT[57:62]))
    # The first two come before the first decision.
    found = later_figures._gap_too_low(saved, rehearsing.short_record())
    assert found == {"GLD": 0, "USO": 3}


def refusing(asked: Rehearsal, **parts: object) -> str:
    """What `--saved` says as it refuses, with no result stored."""
    before = list(asked.store.list(later.RESULTS, None))
    code, out, err = asked.again(asked.root / "000001.json", **parts)
    assert (code, out) == (1, "")
    assert list(asked.store.list(later.RESULTS, None)) == before
    return err


def hold(path: Path, data: bytes) -> None:
    """A saved result as a run leaves it, with its hash beside it."""
    path.write_bytes(data)
    path.with_suffix(".sha256").write_text(later.sha256_of(data))


@pytest.fixture
def loaded(fresh: Rehearsal, ran) -> Rehearsal:
    """A store that holds the module's load and no result, beside the file of that load."""
    asked, _ = ran
    saved = later.read(asked.saved().read_bytes())
    hold(fresh.root / "000001.json", asked.saved().read_bytes())
    fresh.store.create(saved.load, asked.store.get(saved.load), saved.load_sha256)
    return fresh


def test_5_a_file_beside_another_load_record_is_not_sent(loaded: Rehearsal) -> None:
    path = loaded.root / "000001.json"
    saved = later.read(path.read_bytes())
    hold(path, later.encode(replace(saved, load_sha256="0" * 64)))
    assert "is not the record this result came from" in refusing(loaded)


def test_5_a_file_is_not_sent_beside_another_loads_result(loaded: Rehearsal) -> None:
    """So two results never stand for a person to choose between."""
    loaded.store.create(later.RESULTS + "000002.json", b"{}", later.sha256_of(b"{}"))
    assert "of another load. The owner rules" in refusing(loaded)


@pytest.mark.parametrize("fault", ["changed", "no hash"])
def test_5_a_file_that_is_not_the_one_the_run_wrote_is_not_sent(
    loaded: Rehearsal, fault: str
) -> None:
    path = loaded.root / "000001.json"
    if fault == "changed":
        path.write_bytes(path.read_bytes().replace(b'"reads":0', b'"reads":1'))
    else:
        path.with_suffix(".sha256").unlink()
    assert "is not the one its run wrote" in refusing(loaded)


def test_a_saved_file_in_a_git_checkout_refuses(loaded: Rehearsal) -> None:
    subprocess.run(["git", "init", "-q", str(loaded.root)], check=True)
    assert "is inside a git checkout" in refusing(loaded)


def test_the_report_says_where_the_figures_code_is_not_committed(loaded: Rehearsal) -> None:
    loaded.write(later.TEST, "# Changed and not committed\n")
    code, out, _ = loaded.again(loaded.root / "000001.json")
    assert code == 0 and rehearsing.figures_of(out)["worked_out"]["uncommitted"] is True


def test_a_halt_in_the_figures_shows_no_number(loaded: Rehearsal, monkeypatch) -> None:
    def halts(*given: object) -> None:
        raise engine.Halt("USO's mark is 12.5, not above zero")

    monkeypatch.setattr(later_figures, "work_out", halts)
    code, out, err = loaded.again(loaded.root / "000001.json")
    assert (code, err) == (1, "later: USO's mark is # not above zero\n") and "12.5" not in out


@pytest.mark.parametrize("fault", ["format", "strategy"])
def test_5_a_file_this_code_cannot_read_gives_no_figure(loaded: Rehearsal, fault: str) -> None:
    path = loaded.root / "000001.json"
    saved = later.read(path.read_bytes())
    changed = replace(saved, format=2) if fault == "format" else replace(saved, config_hash="0")
    hold(path, later.encode(changed))
    said = "is of format 2" if fault == "format" else "the strategy's file changed since the run"
    code, out, err = loaded.again(path)
    assert code == 1 and said in err and '"edge"' not in out


def test_5_a_repeat_names_the_folder_of_the_load_it_follows(loaded: Rehearsal, ran) -> None:
    """The first load's result reached its folder and not the bucket, so it is sent instead."""
    before, _ = ran
    argv = ("--repeats", "1", "--reason", "the bucket was down")
    # No folder, one that does not exist, one a refused try left, and another load's.
    for name, held in (("refused", "log.txt"), ("other", "load-000002")):
        (loaded.root / name).mkdir()
        (loaded.root / name / held).touch()
    for named in (None, "none", "refused", "other"):
        more = () if named is None else ("--after", str(loaded.root / named))
        code, _, err = loaded.run(*argv, *more, work="second")
        assert code == 1 and "names with --after the work folder" in err
    code, _, err = loaded.run(*argv, "--after", str(before.work()), work="second")
    assert code == 1 and "that folder holds 000001.json" in err
    assert len(loaded.keys()) == 1 and loaded.prices_read == []


@pytest.mark.parametrize("name", ["000001.sha256", "000001.part"])
def test_5_a_result_begun_and_not_finished_is_not_loaded_again(loaded: Rehearsal, name) -> None:
    """The run died as it wrote the result, or a person moved the result away."""
    folder = loaded.work("first")
    folder.mkdir()
    (folder / "load-000001").touch()
    (folder / name).touch()
    argv = ("--repeats", "1", "--reason", "it died", "--after", str(folder))
    code, out, err = loaded.run(*argv, work="second")
    assert (code, out) == (1, "") and f"holds {name}" in err
    assert len(loaded.keys()) == 1 and loaded.prices_read == []


def test_5_the_hash_is_on_the_disk_before_the_result(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A result with no hash beside it could be neither sent nor loaded again."""
    whole = later._write_whole
    monkeypatch.setattr(engine, "trade", lambda *_, **__: engine.Traded(()))

    def full(path: Path, data: bytes) -> None:
        if path.suffix == ".json":
            raise OSError("no space")
        whole(path, data)

    monkeypatch.setattr(later, "_write_whole", full)
    code, _, err = fresh.run()
    # An error the code did not expect gives its kind alone, since its words can hold a value.
    assert (code, err) == (1, "later: OSError\n")
    assert [p.name for p in fresh.work().glob("0*")] == ["000001.sha256"]


def test_5_the_saved_file_counts_the_earlier_uses_the_label_names(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    def trading(loaded: later.step.Loaded, *_: object) -> engine.Traded:
        loaded.label = SimpleNamespace(loads=(1,), reads=(1, 2), settings=("lookback",))
        return engine.Traded(())

    monkeypatch.setattr(engine, "trade", trading)
    fresh.run()
    saved = later.read(fresh.saved().read_bytes())
    assert (saved.loads, saved.reads, saved.settings) == (1, 2, ("lookback",))


def test_5_the_command_asks_a_lake_that_does_not_answer_again(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    class Slow:
        def list(self, prefix: str) -> list[str]:
            return list(fresh.bucket.list(prefix))

        def read(self, key: str, version: str | None = None) -> BucketObject:
            asked.append(key)
            if len(asked) == 1:
                raise StoreUnavailable(key, "no answer")
            return fresh.bucket.read(key, version)

    monkeypatch.setattr(later, "_PAUSE", 0)
    monkeypatch.setattr(engine, "trade", lambda *_, **__: engine.Traded(()))
    fresh.run(lake=Slow())
    assert asked[0] == asked[1] and fresh.saved().exists()


def test_5_a_result_that_cannot_be_read_back_is_not_saved(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(data: bytes, kind: object) -> None:
        raise ValueError("a field")

    monkeypatch.setattr(engine, "trade", lambda *_, **__: engine.Traded(()))
    monkeypatch.setattr(later, "decode", unreadable)
    assert fresh.run()[::2] == (1, "later: ValueError\n")
    assert not list(fresh.work().glob("0*"))


def test_5_a_refused_read_the_trading_went_past_saves_nothing(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    def trading(loaded: later.step.Loaded, *_: object) -> engine.Traded:
        loaded._refused.append((datetime(2010, 6, 1, tzinfo=UTC), "a session past the span"))
        return engine.Traded(())

    monkeypatch.setattr(engine, "trade", trading)
    code, _, err = fresh.run()
    assert code == 1 and "a read was refused: a session past the span" in err
    assert not list(fresh.work().glob("0*"))


def test_5_a_result_the_shares_do_not_give_makes_no_figure(
    ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = later_figures.strategy_result

    def off(*given, **named):
        found = whole(*given, **named)
        first = found.days[0]._replace(before_cost=found.days[0].before_cost + 1)
        return found._replace(days=(first, *found.days[1:]))

    monkeypatch.setattr(later_figures, "strategy_result", off)
    with pytest.raises(engine.Halt, match="do not give the result of every session"):
        later_figures.run_of(later.read(ran[0].saved().read_bytes()), rehearsing.short_record())


def test_5_a_saved_file_that_lost_a_fill_makes_no_figure(ran) -> None:
    saved = later.read(ran[0].saved().read_bytes())
    with pytest.raises(engine.Halt, match="and the strategy's book"):
        later_figures.run_of(replace(saved, fills=saved.fills[:-1]), rehearsing.short_record())


def test_5_a_folder_that_will_not_sync_loses_no_result(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync = later.os.fsync

    def files_only(held: int) -> None:
        if stat.S_ISDIR(later.os.fstat(held).st_mode):
            raise OSError("no such call")
        sync(held)

    monkeypatch.setattr(engine, "trade", lambda *_, **__: engine.Traded(()))
    monkeypatch.setattr(later.os, "fsync", files_only)
    code, out, err = fresh.run()
    assert code == 1 and "OSError" in err and "the result is saved" not in out
    assert sorted(p.name for p in fresh.work().glob("0*")) == ["000001.json", "000001.sha256"]


def test_5_a_real_run_holds_the_lock_a_repeat_looks_for(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    met = []

    def trading(*given, **named) -> None:
        with pytest.raises(later.Halt, match="is still running"):
            later._refuse_a_saved_result(1, fresh.work())
        met.append(True)
        raise OSError("stop here")

    monkeypatch.setattr(engine, "trade", trading)
    assert fresh.run()[0] == 1 and met == [True]


def test_5_a_result_saved_as_the_run_ends_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock is asked for first, so a run that ends in between has saved its result."""
    (tmp_path / "load-000001").touch()
    monkeypatch.setattr(later.fcntl, "flock", lambda *_: (tmp_path / "000001.json").touch())
    with pytest.raises(later.Halt, match="holds 000001.json"):
        later._refuse_a_saved_result(1, tmp_path)


def test_5_a_load_still_running_is_not_repeated(loaded: Rehearsal) -> None:
    """Its result is not saved yet, so nothing else says that one may still come."""
    folder = loaded.work("first")
    folder.mkdir()
    (folder / "load-000001").touch()
    argv = ("--repeats", "1", "--reason", "it looked stuck", "--after", str(folder))
    with later._logged(folder / "log.txt"):
        code, out, err = loaded.run(*argv, work="second")
    assert (code, out) == (1, "") and "is still running" in err
    assert len(loaded.keys()) == 1 and loaded.prices_read == []
    later._refuse_a_saved_result(1, folder)


def test_5_a_repeat_of_an_older_load_reads_no_price_beside_a_newer_one(loaded: Rehearsal) -> None:
    """Load 1 was void, and load 2 saved a result the bucket never got."""
    step = later.step
    first = later.decode(loaded.store.get(step.load_key(1)), step.LoadRecord)
    second = later.encode(replace(first, number=2, repeats=1, reason="the disk was full"))
    loaded.store.create(step.load_key(2), second, later.sha256_of(second))
    loaded.work("void").mkdir()
    (loaded.work("void") / "load-000001").touch()
    argv = ("--repeats", "1", "--reason", "again", "--after", str(loaded.work("void")))
    code, out, err = loaded.run(*argv, work="third")
    assert (code, out) == (1, "") and "load 2 is the newest" in err
    assert len(loaded.keys()) == 2 and loaded.prices_read == []


def test_5_a_full_disk_leaves_no_file_under_the_results_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(handle: int) -> None:
        raise OSError("no space left")

    path = tmp_path / "000001.json"
    monkeypatch.setattr(later.os, "fsync", full)
    with pytest.raises(OSError, match="no space"):
        later._write_whole(path, b"half of it")
    assert not path.exists()
    monkeypatch.undo()
    later._write_whole(path, b"all of it")
    assert [p.name for p in tmp_path.iterdir()] == ["000001.json"]


# What a run refuses before a load


def test_a_work_folder_in_a_git_checkout_refuses(fresh: Rehearsal) -> None:
    for inside in (fresh.checkout / "new" / "work", fresh.checkout / "src"):
        assert "is inside a git checkout" in refused(fresh, work=str(inside))
    # Another checkout, such as a second worktree, holds the repository's files too.
    other = fresh.root / "other"
    held_out.git(fresh.checkout, "worktree", "add", "--quiet", "--detach", str(other))
    assert "is inside a git checkout" in refused(fresh, work=str(other / "work"))


def test_a_work_folder_git_will_not_speak_of_refuses(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = "fatal: detected dubious ownership in repository"
    asked = SimpleNamespace(run=lambda *a, **k: SimpleNamespace(returncode=128, stderr=said))
    monkeypatch.setattr(later, "subprocess", asked)
    assert "is inside a git checkout" in refused(fresh)


def test_a_work_folder_that_holds_a_file_refuses(fresh: Rehearsal) -> None:
    fresh.work().mkdir()
    (fresh.work() / "left.json").write_text("{}")
    assert "the work folder is not empty" in refused(fresh)


def test_a_run_is_made_from_the_written_tests_commit_after_main_moved(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = fresh.github.last_change(later.TEST)
    fresh.write("docs/other.md", "# Merged since\n")
    fresh.merge()
    held_out.git(fresh.checkout, "checkout", "--quiet", named)

    def reached(*given: object) -> None:
        raise engine.Halt("the run began")

    monkeypatch.setattr(later.engine, "trade", reached)
    code, out, err = fresh.run()
    assert code == 1 and "load 1 is recorded" in out and "the run began" in err


def test_the_code_that_runs_is_the_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    later._refuse_other_code(later.step.CHECKOUT)
    with pytest.raises(engine.Halt, match="is not this checkout's"):
        later._refuse_other_code(tmp_path)
    # The command's own file alone, from somewhere else.
    monkeypatch.setattr(later, "__file__", str(tmp_path / "later.py"))
    with pytest.raises(engine.Halt, match="is not this checkout's"):
        later._refuse_other_code(later.step.CHECKOUT)


def test_the_command_opens_the_bucket_and_the_lake_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: dict[str, tuple[str, ...]] = {}

    def run(*_: object, **__: object) -> Path:
        raise engine.Halt("a stand-in loads nothing")

    signed_in = SimpleNamespace(method=lambda: "login", s3=lambda: None)
    monkeypatch.setattr(later, "AwsClients", lambda region: signed_in)
    monkeypatch.setattr(later, "S3Store", lambda _, *given: opened.update(store=given))
    monkeypatch.setattr(later, "S3Bucket", lambda _, *given: opened.update(lake=given))
    monkeypatch.setattr(later, "run", run)
    argv = ("--bucket", "b", "--prefix", "p", "--work", "w", "--by", "x")
    assert later.main(argv, err=io.StringIO()) == 1
    assert opened == {"store": ("b",), "lake": ("b", "p")}


def test_the_command_checks_whose_code_runs_before_it_loads(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    signed_in = SimpleNamespace(method=lambda: "login", s3=lambda: None)
    monkeypatch.setattr(later, "AwsClients", lambda region: signed_in)
    monkeypatch.setattr(later, "S3Store", lambda client, bucket: fresh.store)
    monkeypatch.setattr(later, "S3Bucket", lambda client, bucket, prefix: fresh.bucket)
    monkeypatch.setattr(later.trading, "__file__", str(tmp_path / "trading.py"))
    argv = ("--bucket", "b", "--prefix", "p", "--work", str(fresh.work()), "--by", "someone")
    err = io.StringIO()
    code = later.main(argv, err=err, github=fresh.github, checkout=fresh.checkout)
    assert code == 1 and "is not this checkout's" in err.getvalue()
    assert (fresh.keys(), fresh.prices_read) == ([], [])


def test_a_run_stopped_by_hand_says_so_on_one_line(fresh: Rehearsal, monkeypatch) -> None:
    def stopped(*given: object, **more: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(later, "run", stopped)
    assert fresh.run() == (1, "", "later: stopped by hand\n")


def test_a_mistyped_argument_is_not_repeated(fresh: Rehearsal) -> None:
    assert "/a/path" not in refused(fresh, "--wrok", "/a/path")
    # A shortened name is a mistyped one too.
    assert "an argument is unknown" in refused(fresh, "--rep", "1")


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (("--work", "w", "--by", "x"), "a run names --prefix, --work and --by"),
        (("--saved", "1.json", "--repeats", "1"), "takes nothing a run does"),
        (("--saved", "1.json"), "no AWS login was found"),
    ],
)
def test_a_command_that_cannot_run_asks_for_what_it_lacks(
    monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...], said: str
) -> None:
    monkeypatch.setattr(later, "AwsClients", lambda _: SimpleNamespace(method=lambda: None))
    err = io.StringIO()
    assert later.main(["--bucket", "b", *argv], err=err) == 1 and said in err.getvalue()


def test_the_command_loads_the_window_the_written_test_names(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[object] = []

    def run(*span: object, **_: object) -> Path:
        given.extend(span)
        raise engine.Halt("a stand-in loads nothing")

    monkeypatch.setattr(later, "run", run)
    argv = ("--bucket", "b", "--prefix", "p", "--work", "w", "--by", "x")
    later.main(argv, store=fresh.store, lake=fresh.bucket, err=io.StringIO())
    assert given == [date(2012, 4, 10), date(2026, 9, 3), later.TEST]


def test_a_message_names_no_bucket_and_no_folder(fresh: Rehearsal) -> None:
    given = later._arguments(["--bucket", "a-bucket", "--saved", "/a/b/1.json"])
    said = later._said(engine.Halt(f"a-bucket lacks /a/b/1.json and {Path.home()}/x"), given)
    assert said == "<given> lacks <given> and ~/x"
    # A void run's words have their digits hidden, and one folder's path can start another's.
    argv = ["--bucket", "b-2026", "--prefix", "p", "--by", "x"]
    for work, after in (("/w/7/again", "/w/7"), ("/w/7", "/w/7/again")):
        given = later._arguments([*argv, "--work", work, "--after", after])
        said = later._said(engine.Void("b-2026 lacks /w/7/again and /w/7", 1), given)
        assert "<given> lacks <given> and <given>, after 1" in said


def _no_room(words: str) -> None:
    raise OSError("no space left")


def test_a_log_line_goes_to_the_work_folder_alone(
    tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    held = logging.getLogger().handlers[:]
    with later._logged(tmp_path / "log.txt"):
        logging.getLogger("ithildinruntime.data.mirror").error("a path of %s", tmp_path)
    assert str(tmp_path) in (tmp_path / "log.txt").read_text()
    spilled = capfd.readouterr()
    assert str(tmp_path) not in spilled.out + spilled.err
    assert logging.getLogger().handlers == held
    # A disk with no room for the line prints nothing either.
    with later._logged(tmp_path / "full.txt"):
        logging.getLogger().handlers[-1].stream.close()
        logging.getLogger().handlers[-1].stream = SimpleNamespace(
            write=_no_room, flush=lambda: None, close=lambda: None
        )
        logging.getLogger("ithildinruntime.data.mirror").error("a path of %s", tmp_path)
    spilled = capfd.readouterr()
    assert spilled.out + spilled.err == ""


# Tests 5 and 6. Each fault voids the run, and prints no price, position or result


class Losing:
    """The lake, with one session's price file gone once the record is stored."""

    def __init__(self, lake: Bucket, day: date) -> None:
        self.lake, self.day = lake, day

    def list(self, prefix: str) -> list[str]:
        return list(self.lake.list(prefix))

    def read(self, key: str, version: str | None = None) -> BucketObject:
        if self.day.isoformat() in key:
            raise BlobMissing(key, "gone")
        return self.lake.read(key, version)


SECRET = "a price of 123.45 and 678 shares"


def _stale_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    caps = engine.caps_on(date(2009, 1, 5))
    monkeypatch.setattr(engine, "caps_on", lambda day: caps)


def _raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*given: object) -> None:
        raise ValueError(SECRET)

    monkeypatch.setattr(engine, "_entry", broken)


def _halts(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: object, snapshot: object) -> None:
        raise engine.Halt(SECRET)

    monkeypatch.setattr("ithildinruntime.alpha.BollingerSpread.forecast", broken)


FAULTS = {
    "a price file is gone": (None, "not in the bucket, so the data is not ready"),
    "the stress record is old": (_stale_caps, "halted"),
    "code raises": (_raises, "ValueError was raised"),
    "the model halts for another reason": (_halts, "halted"),
}


@pytest.mark.parametrize("fault", FAULTS)
def test_5_and_6_a_fault_voids_the_run_and_shows_no_number(
    fresh: Rehearsal, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture, fault: str
) -> None:
    """A repeat then names the load that failed, and goes through."""
    broken, said = FAULTS[fault]
    changes = {} if broken else {"lake": Losing(fresh.bucket, SHORT[60])}
    with monkeypatch.context() as patched:
        if broken:
            broken(patched)
        code, out, err = fresh.run(**changes)
    assert (code, out) == (1, "load 1 is recorded, and the run begins\n")
    assert "the run is void and reports no figure" in err and said in err
    if fault == "code raises":
        assert re.fullmatch(
            r"later: the run is void and reports no figure: ValueError was raised[^:]*, "
            r"after \d+ decisions\n",
            err,
        )
    (count,) = re.findall(r"\d[\d.,]*", err)
    assert int(count) in (0, 1) and err.endswith(f"after {count} decisions\n")
    spilled = capfd.readouterr()
    assert SECRET not in spilled.out + spilled.err
    assert not fresh.saved().exists()
    # The repeat is refused until it names the load, before any price is read again.
    read = len(fresh.prices_read)
    code, _, err = fresh.run(work="second")
    assert code == 1 and "names that load and why it is loaded again" in err
    assert len(fresh.prices_read) == read
    if fault == "a price file is gone":
        code, out, err = fresh.run(
            *("--repeats", "1", "--reason", "a price file was gone"),
            *("--after", str(fresh.work())),
            work="third",
        )
        assert (code, err) == (0, "") and out.startswith("load 2 is recorded")
        assert rehearsing.figures_of(out)["earlier"]["loads"] == 1
        record = json.loads(fresh.store.get(fresh.keys()[-1]))
        assert (record["by"], record["repeats"]) == (rehearsing.BY, 1)
        assert record["reason"] == "a price file was gone"


def crossed_on(bad: date, monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the made-up lake hold one bar of USO whose high is below its low."""
    plain = made._csv

    def crossed(ticker: str, closes: dict[date, Decimal]) -> bytes:
        rows = plain(ticker, closes).decode().splitlines()
        for n, row in enumerate(rows):
            if ticker == "USO" and row.startswith(bad.isoformat()):
                day, opened, high, low, close = row.split(",")
                rows[n] = ",".join([day, opened, low, high, close])
        return ("\n".join(rows) + "\n").encode()

    monkeypatch.setattr(made, "_csv", crossed)


def over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: int
) -> tuple[later.Saved, list[date]]:
    """The run over `LONG` with a contradictory bar at one place, and the sessions it halted."""
    walks = {"GLD": made.walk(LONG, 28, 110.0, 0.01), "USO": made.walk(LONG, 1028, 288.0, 0.02)}
    crossed_on(LONG[bad], monkeypatch)
    lake, sha = rehearsing.lake_of(tmp_path / "lake", walks, rehearsing.AS_OF)
    given = {"kinds": made.KINDS, "splits": recorded.all_covered(["GLD", "USO"])}
    asked = Rehearsal(tmp_path / "run", lake, LONG[0], LONG[-1], sha, **given)
    code, out, err = asked.run()
    assert (code, err) == (0, "")
    saved = later.read(asked.saved().read_bytes())
    return saved, [e.session for e in saved.events if e.kind == engine.BAD_BAR]


LONG = made.days(date(2010, 3, 1), date(2010, 12, 31))[:135]


@pytest.mark.parametrize("bad", [59, 66])
def test_5_a_bar_whose_prices_contradict_each_other_halts_sixty_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: int
) -> None:
    """The first is read before any order, and the second one session after one."""
    saved, halted = over(tmp_path, monkeypatch, bad)
    assert halted == LONG[bad : bad + 60]
    # The bar's high is below its low, and its close can be below its low as well.
    assert {f.session for f in saved.flagged} == {LONG[bad]}
    (crossed,) = [f for f in saved.flagged if f.rule == spikes.CONTRADICT]
    assert crossed.read_on == tuple(halted)
    figures = later_figures.work_out(saved, "", {}, recorded.all_covered(["GLD", "USO"]))
    # The high is what is flagged, and the bar's close is what valued the position.
    (used,) = [used for _, _, rule, _, used in figures["flags"] if "high" in rule]
    assert used == ("the position's value" if bad == 66 else "neither")
    assert figures["last_bar"] is False
    # Each order fills at its own decision's close, the one before the bar included, and the
    # position is kept until the prices are read again.
    traded = {load_sessions().opened_by(fill.at).day for fill in saved.fills}
    assert not traded & set(halted)
    assert (LONG[bad - 1] in traded) == (bad == 66)
    assert {d for d in LONG[bad + 60 :] if d in traded}


def test_5_a_contradictory_bar_near_the_end_leaves_the_last_position_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved, halted = over(tmp_path, monkeypatch, 125)
    assert halted == LONG[125:]
    held = {
        leg: sum((f.qty for f in saved.fills if f.instrument == leg), Decimal(0))
        for leg in (GLD, USO)
    }
    assert all(held.values()) and saved.held == held
    # On the last session nothing later puts a wrong close right, so the owner rules.
    record, last = recorded.all_covered(["GLD", "USO"]), saved.sessions[-1]
    (crossed,) = [f for f in saved.flagged if f.rule == spikes.CONTRADICT]
    alone = replace(
        saved, fills=tuple(f for f in saved.fills if f.instrument == GLD), held={GLD: held[GLD]}
    )
    for run, changed, ruled in (
        (saved, {"session": last}, True),
        (saved, {"session": saved.sessions[-2]}, False),
        (saved, {"session": last, "rule": spikes.MOVE}, False),
        (alone, {"session": last}, False),
    ):
        ended = replace(run, flagged=(replace(crossed, **changed),))
        figures = later_figures.work_out(ended, "", {}, record)
        assert figures["last_bar"] is ruled
        said = "The owner rules, because the last bar contradicts itself"
        assert (said in later_figures.tables(figures)["verdict"]) is ruled


def test_5_a_flagged_close_an_order_filled_at_is_named_as_a_fill(ran) -> None:
    saved, record = later.read(ran[0].saved().read_bytes()), rehearsing.short_record()
    day = load_sessions().opened_by(next(f.at for f in saved.fills if f.instrument == USO)).day
    flag = engine.Flagged(USO, day, spikes.BELOW_LOW, "close", Decimal(1), Decimal(2), (day,))
    figures = later_figures.work_out(replace(saved, flagged=(flag,)), "", {}, record)
    assert [used for *_, used in figures["flags"]] == ["a fill"]
    assert figures["decisions"]["read_a_flag"] == 1


def test_5_a_refused_close_values_the_position_as_it_arrived(ran) -> None:
    """A wrong close swings two sessions by one amount, and its whole result stays."""
    saved, record = later.read(ran[0].saved().read_bytes()), rehearsing.short_record()
    filled = {load_sessions().opened_by(f.at).day for f in saved.fills}
    run, _ = later_figures.run_of(saved, record)
    # A held position with no fill, as a decision that read a refused bar leaves one.
    day = next(
        d
        for d, dollars in zip(run.sessions, run.dollars, strict=True)
        if dollars.all() and d not in filled
    )

    def at(times: int) -> later.Saved:
        closes = tuple(
            replace(c, closes={**c.closes, USO: c.closes[USO] * times}) if c.session == day else c
            for c in saved.closes
        )
        flag = engine.Flagged(
            USO, day, spikes.CONTRADICT, "close", closes[0].closes[USO], 0, (day,)
        )
        return replace(saved, closes=closes, flagged=(flag,))

    wrong, _ = later_figures.run_of(at(10), record)
    apart = [n for n, moved in enumerate(wrong.before != run.before) if moved]
    n = run.sessions.index(day)
    assert apart == [n, n + 1] and wrong.before.sum() == pytest.approx(run.before.sum(), abs=1e-6)
    figures = later_figures.work_out(at(10), "", {}, record)
    assert abs(figures["edge"]) < abs(later_figures.work_out(saved, "", {}, record)["edge"])
    assert [used for *_, used in figures["flags"]] == ["the position's value"]
    # It halts the decisions that read it, so it is counted there and not here.
    assert figures["decisions"]["read_a_flag"] == 0
    # At a close of zero there is no figure at all.
    with pytest.raises(engine.Halt, match="not above zero"):
        later_figures.work_out(at(0), "", {}, record)


def test_5_the_loss_stop_can_fire_on_a_session_the_model_cannot_answer(tmp_path: Path) -> None:
    """Both are recorded, one decision is not made, and the run goes on."""
    walks = rehearsing.short_closes()
    day = next(
        d
        for d, unit in zip(SHORT[59:], rehearsing.units(*walks.values()), strict=True)
        if unit == "x"
    )
    # Both funds move together, so the model still has no answer and the position loses.
    walks = {**walks, "GLD": rehearsing.shocked(walks["GLD"], day, "0.75")}
    asked = rehearsing.short(tmp_path, walks)
    code, _, err = asked.run()
    assert (code, err) == (0, "")
    saved = later.read(asked.saved().read_bytes())
    kinds = {e.kind for e in saved.events if e.session == day}
    assert {engine.STOP, engine.UNDECIDED} <= kinds
    figures = later_figures.work_out(saved, "", {}, rehearsing.short_record())
    lost = {e.session for e in saved.events if e.kind in engine.NOT_MADE}
    assert figures["decisions"]["made"] == len(saved.sessions) - len(lost)
    stopped = {e.session for e in saved.events if e.kind == engine.STOP}
    assert day in stopped and figures["decisions"]["not_made"][engine.STOP] == len(stopped)


def test_5_an_order_the_gate_refuses_is_a_decision_not_made(tmp_path: Path) -> None:
    """A reversal passes `max_gross` on the way, though its target is inside it."""
    days = made.days(later.FIRST, later.LAST)
    walks = {"GLD": made.walk(days, 1, 160.0, 0.01), "USO": made.walk(days, 2, 290.0, 0.02)}
    days = days[1044 : 1044 + 60 + 8]
    lake, sha = rehearsing.lake_of(
        tmp_path / "lake",
        {t: {d: c[d] for d in days} for t, c in walks.items()},
        date(2026, 11, 22),
    )
    given = {"kinds": made.KINDS, "splits": recorded.all_covered(["GLD", "USO"])}
    asked = Rehearsal(tmp_path / "run", lake, days[0], days[-1], sha, **given)
    asked.run()
    saved = later.read(asked.saved().read_bytes())
    ((refused_on, kind, why),) = [(e.session, e.kind, e.why) for e in saved.events]
    assert kind == engine.GATE and "on max_gross" in why
    traded = {load_sessions().opened_by(fill.at).day for fill in saved.fills}
    assert refused_on not in traded and {d for d in saved.sessions if d > refused_on} <= traded


@pytest.mark.parametrize("limit", ["position", "in_doubt", "max_open_orders", "split"])
def test_5_a_refusal_on_anything_but_size_is_not_one_the_run_goes_on_from(limit: str) -> None:
    said = "nothing is sent: the gate refused ith-1 on {}, at 2 against its bound of 1"
    assert engine._GATE.fullmatch(said.format("max_gross"))
    assert not engine._GATE.fullmatch(said.format(limit))
    # A second fault joined to a refusal is no plain refusal.
    assert not engine._GATE.fullmatch(said.format("max_gross") + ". the store gave no answer")


REFUSED = "nothing is sent: the gate refused ith-1 on max_gross, at 2 against its bound of 1"
MODEL, UNREAD = "alpha/chan_bollinger", "the bucket did not answer"
FIRED = (
    "the day's loss of 3074.5146 is past its stop of 993.6000, "
    "measured from the valuation of 2010-05-26"
)


@pytest.mark.parametrize(
    ("halts", "ended", "fired", "said"),
    [
        ({engine.SEND_STAGE: "the account is held"}, (), None, "execution/send halted"),
        ({engine.SEND_STAGE: f"{REFUSED}. {UNREAD}"}, (), None, "execution/send halted"),
        ({engine.DATA_STAGE: f"{{bad}}; {UNREAD}"}, (), None, "data halted"),
        (
            {MODEL: "{unsure}", engine.RECOVER_STAGE: UNREAD},
            (),
            None,
            "execution/recover halted",
        ),
        ({MODEL: UNREAD, engine.SEND_STAGE: FIRED}, (), "stored", "alpha/"),
        ({engine.SEND_STAGE: f"{FIRED}. {UNREAD}"}, (), "stored", "execution/send halted"),
        ({engine.SEND_STAGE: f"{UNREAD}. {FIRED}"}, (), "stored", "execution/send halted"),
        (
            {MODEL: "{unsure}", engine.PORTFOLIO_STAGE: "a", engine.SEND_STAGE: f"b. {FIRED}"},
            (),
            "stored",
            "execution/send halted",
        ),
        ({engine.SEND_STAGE: FIRED}, (), "unstored", "was not stored"),
        ({}, (), "stored", "was not stored"),
        ({}, ("REJECTED",), None, "an order ended"),
    ],
)
def test_5_what_the_page_does_not_list_voids_the_run(
    monkeypatch: pytest.MonkeyPatch,
    halts: dict[str, str],
    ended: tuple[str, ...],
    fired: str | None,
    said: str,
) -> None:
    """One row for each rule of `_judge`, over stand-ins for the journal and the stage's file."""
    words = {
        "bad": engine._EXPECTED[engine.DATA_STAGE][0],
        "unsure": engine._EXPECTED["alpha"][0],
    }
    stop = None if fired is None else SimpleNamespace(stored=fired == "stored" or None, seq=1)
    journal = SimpleNamespace(view=lambda: SimpleNamespace(stop=SimpleNamespace(standing=stop)))
    orders = tuple(SimpleNamespace(state=engine.OrderState[state]) for state in ended)
    monkeypatch.setattr(engine, "_entry", lambda *given: SimpleNamespace(cut=(), orders=orders))
    halts = {stage: why.format(**words) for stage, why in halts.items()}
    traded, day = engine.Traded(()), SHORT[60]
    at = load_sessions().session(day).close
    with pytest.raises(engine.Void, match=re.escape(said)):
        engine._judge(traded, SimpleNamespace(storage=None), journal, day, at, halts, None, 1)


def test_5_a_flag_is_kept_with_each_decision_that_read_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later decision can be the first to flag an old move, once calmer sessions weigh it."""
    old, new = (
        SimpleNamespace(session=SHORT[n], rule="move", field="close", price=1, against=2)
        for n in (30, 60)
    )
    journal = SimpleNamespace(view=lambda: SimpleNamespace(stop=SimpleNamespace(standing=None)))
    monkeypatch.setattr(engine, "_entry", lambda *given: SimpleNamespace(cut=(), orders=()))
    traded = engine.Traded(())
    # The first decision reads one price that two parts of a rule flag.
    for n, flags in ((60, (new, new)), (61, (old, new)), (62, ())):
        at, read = load_sessions().session(SHORT[n]).close, SimpleNamespace(flags={GLD: flags})
        engine._judge(
            traded, SimpleNamespace(storage=None), journal, SHORT[n], at, {}, read, n - 60
        )
    kept = {f.session: f.read_on for f in traded.flagged.values()}
    assert kept == {SHORT[30]: (SHORT[61],), SHORT[60]: (SHORT[60], SHORT[61])}


@pytest.mark.parametrize("fault", ["an order still works", "a session has no close"])
def test_5_what_is_left_after_the_last_session_voids_the_run(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    live = ("ith-1",) if "order" in fault else ()
    view = SimpleNamespace(live=live, fills={}, book=SimpleNamespace(positions_by_strategy={}))
    monkeypatch.setattr(engine, "_fill", lambda *given: None)
    made_up = SimpleNamespace(storage=None, table=SimpleNamespace(strategies=[STRATEGY]))
    traded = SimpleNamespace(sessions=SHORT[-1:], closes={SHORT[-1]: {GLD: Decimal(1)}})
    said = "still working" if "order" in fault else "USO has no close"
    with pytest.raises(engine.Void, match=said):
        engine._settle(traded, made_up, SimpleNamespace(view=lambda: view), None, None, 1)


def test_5_a_leg_read_from_files_of_two_dates_halts() -> None:
    days = SHORT[:2]
    old, new = (
        replace(bar(GLD, day, Decimal(100)), basis="adjusted", source_as_of=as_of)
        for day, as_of in zip(days, (date(2010, 12, 1), date(2010, 12, 2)), strict=True)
    )
    held = SimpleNamespace(snapshot=SimpleNamespace(bars={GLD: {"1d": (old, new)}}))
    kept = engine._Kept(
        SimpleNamespace(read=lambda at, report: held), SimpleNamespace(closes={}, as_of={})
    )
    with pytest.raises(engine.Halt, match="GLD are from files of two dates"):
        kept.read(None, None)


def test_6_every_number_of_a_message_is_hidden() -> None:
    assert engine.hidden("a loss of 1,465.5 on 2020-03-09") == "a loss of # on #-#-#"
    assert str(engine.Void("12.5 shares", 7)) == "# shares, after 7 decisions"


# The bucket the run reads


def test_a_read_that_got_no_answer_is_asked_again_and_the_manifest_is_read_once() -> None:
    class Slow:
        def __init__(self) -> None:
            self.asked: list[str] = []

        def read(self, key: str, version: str | None = None) -> BucketObject:
            self.asked.append(key)
            if len(self.asked) < 3:
                raise StoreUnavailable(key, "no answer")
            return BucketObject(key=key, data=b"x", version=version or "1", sha256=None)

    slow, waits = Slow(), []
    steady = later.Steady(slow, waits.append)
    assert steady.read(MANIFEST).data == steady.read(MANIFEST).data == b"x"
    assert (len(slow.asked), len(waits)) == (3, 2)
    assert steady.read("bars/a", "3").version == "3"
    assert slow.asked[-1] == "bars/a"


def test_a_lake_that_never_answers_is_asked_six_times_over_most_of_a_minute() -> None:
    asked: list[str] = []

    class Shut:
        def read(self, key: str, version: str | None = None) -> BucketObject:
            asked.append(key)
            raise StoreUnavailable(key, "no answer")

    waits: list[float] = []
    with pytest.raises(StoreUnavailable):
        later.Steady(Shut(), waits.append).read("bars/a")
    assert (len(asked), waits) == (6, [10.0] * 5)


# The bar


def test_the_page_quotes_the_figures_and_the_code() -> None:
    """Entry 1's rates, and each number the code decides by."""
    page = " ".join((later.step.CHECKOUT / later.TEST).read_text(encoding="utf-8").split())
    once, stated = entry_1()["once"], LinearCostModel(STRATEGY).stated()
    decided = len(made.days(later.FIRST, later.LAST)[59:])
    needed = math.ceil(later_figures.MADE * decided)
    gaps = {
        leg: next(t.per_dollar for t in stated.terms[leg] if t.kind is CostKind.GAP)
        for leg in (GLD, USO)
    }
    too_low = {leg: f"{later_figures.HALF_CENT / gap:.0f}" for leg, gap in gaps.items()}
    for said in (
        f"a ratio of {entry_1()['backtest']['edge']:.2f}, passes {once['full']:.0%} of the time",
        f"half that edge passes {once['half']:.0%} of the time",
        f"no edge passes {once['passes']['blocks of 15']:.0%} of the time",
        f"that would be {once['passes']['drift kept']:.0%}, and "
        f"{once['passes']['drift reversed']:.0%} if it reversed",
        f"passes 4 times in 5 is a ratio of {once['smallest']:.2f}",
        f"which is {needed:,} of {decided:,}",
        f"past the {decided - needed} a pass or a fail allows",
        f"{gaps[GLD] * 100:.4f} percent for GLD and {gaps[USO] * 100:.3f} percent for USO",
        f"a GLD share cost less than about ${too_low[GLD]}, "
        f"or a USO share less than about ${too_low[USO]}.",
        f"runs {later_figures.RUNS:,} times from the seed {later_figures.SEED}",
    ):
        assert re.sub(r"(\d)%", r"\1 percent", said) in page, said


def test_the_bar_is_the_one_entry_1_set_before_these_years_were_read() -> None:
    once = entry_1()["once"]
    assert (once["bar"], once["level"]) == (later_figures.BAR, later_figures.LEVEL)
    decided = made.days(later.FIRST, later.LAST)[59:]
    assert (len(decided), later_figures.LEVEL) == sample.ONCE
    assert decided[0] == date(2012, 7, 3)
    assert math.ceil(later_figures.MADE * len(decided)) == 3385


@pytest.mark.parametrize(
    ("edge", "lost", "verdict"),
    [
        ("0.4", 0, "pass"),
        ("0.4", 3, "pass"),
        ("0.39999", 0, "fail"),
        ("0.9", 4, "neither"),
        ("-1", 4, "neither"),
    ],
)
def test_the_outcome_needs_the_bar_and_the_decisions(
    ran, monkeypatch: pytest.MonkeyPatch, edge: str, lost: int, verdict: str
) -> None:
    saved = later.read(ran[0].saved().read_bytes())
    found = later_figures.sharpe_ratio([1.0, 2.0, 4.0], later_figures.G)
    monkeypatch.setattr(
        later_figures, "sharpe_ratio", lambda *given: found._replace(ratio=float(edge))
    )
    events = tuple(engine.Event(day, engine.GATE, "") for day in saved.sessions[:lost])
    figures = later_figures.work_out(
        replace(saved, events=events), "0" * 64, {}, rehearsing.short_record()
    )
    assert figures["verdict"] == verdict
