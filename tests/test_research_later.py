"""The command that runs the one test on later years, for #922, over made-up prices alone.

`tests/support/later.py` holds the made-up window. No test here reads a price of the window
the command is for, or the file its run will save. Tests 1 to 6 are the issue's.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from research.chan_bollinger import engine, later, later_figures, sample
from research.chan_bollinger.runs import STRATEGY
from research.chan_bollinger.tables import load as entry_1

from ithildinruntime.core import (
    BlobMissing,
    Bucket,
    BucketObject,
    CostSchedule,
    InstrumentId,
    StoreUnavailable,
    load_sessions,
)
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.data.mirror import MANIFEST
from tests.support import later as rehearsing
from tests.support import made_lake as made
from tests.support import splits as recorded
from tests.support.later import GLD, SHOCK, SHORT, SPLIT, USO, Rehearsal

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
    assert met[:2] == [(SHOCK, engine.FLAG), (SHOCK, engine.STOP)]
    assert [kind for _, kind in met[2:]] == [engine.UNDECIDED] * 3
    assert figures["decisions"] == {
        "made": 58,
        "needed": 59,
        "not_made": {engine.STOP: 1, engine.UNDECIDED: 3},
        "limit_cut": 0,
        "flagged": 1,
    }
    assert figures["verdict"] == "neither"
    assert (figures["positions"], figures["open_at_the_end"]) == (3, 0)
    assert figures["label"] == "exploratory and in-sample"
    # Every table carries the label.
    titles = [line for line in out.splitlines() if line.startswith("**Table:**")]
    assert len(titles) == 4 and all(later_figures.LABEL in title for title in titles)
    assert [day.session for day in saved.closes] == SHORT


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
    fresh.store.create(saved.load, asked.store.get(saved.load), saved.load_sha256)

    class Shut:
        def get(self, key: str) -> bytes:
            return fresh.store.get(key)

        def create(self, key: str, data: bytes, sha256: str) -> str:
            raise StoreUnavailable(key, "no answer")

    code, said, err = fresh.again(path, store=Shut())
    assert (code, said) == (1, "") and "the bucket did not answer" in err
    code, said, _ = fresh.again(path)
    assert code == 0 and rehearsing.figures_of(said) == rehearsing.figures_of(out)
    # Another result never takes the place of the first.
    path.write_bytes(held.replace(b'"reads":0', b'"reads":1'))
    code, said, err = fresh.again(path)
    assert (code, said) == (1, "") and "holds another result" in err


def test_5_nothing_is_loaded_again_once_a_result_is_saved(ran) -> None:
    asked, _ = ran
    code, out, err = asked.run("--repeats", "1", "--reason", "again", work="second")
    assert (code, out) == (1, "") and "nothing is loaded again" in err
    assert len(asked.keys()) == 1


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


def test_5_a_bar_whose_prices_contradict_each_other_is_a_halted_decision(tmp_path: Path) -> None:
    """The file holds one on the last session, whose high is below its low."""
    first, last = SHORT[0], SHORT[61]
    walks = {
        leg: {d: c for d, c in rehearsing.short_closes()[leg].items() if d <= last}
        for leg in ("GLD", "USO")
    }

    def crossed(ticker: str, closes: dict[date, Decimal]) -> bytes:
        *rows, ended = plain(ticker, closes).decode().splitlines()
        day, opened, high, low, close = ended.split(",")
        return ("\n".join([*rows, ",".join([day, opened, low, high, close])]) + "\n").encode()

    plain = made._csv
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(made, "_csv", crossed)
        lake, sha = rehearsing.lake_of(tmp_path / "lake", walks, rehearsing.AS_OF)
    given = {"kinds": made.KINDS, "splits": recorded.all_covered(["GLD", "USO"])}
    asked = Rehearsal(tmp_path / "run", lake, first, last, sha, **given)
    # The run is too short to trade, so it has no ratio, and its file is what shows the event.
    asked.run()
    saved = later.read(asked.saved().read_bytes())
    assert (last, engine.BAD_BAR) in [(e.session, e.kind) for e in saved.events]
    assert {e.session for e in saved.events} == {last}
    assert [day.session for day in saved.closes][-1] == last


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
    assert engine._GATE.match(said.format("max_gross"))
    assert not engine._GATE.match(said.format(limit))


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
            return BucketObject(key=key, data=b"x", version="1", sha256=None)

    slow, waits = Slow(), []
    steady = later.Steady(slow, waits.append)
    assert steady.read(MANIFEST).data == steady.read(MANIFEST).data == b"x"
    assert (len(slow.asked), len(waits)) == (3, 2)
    steady.read("bars/a")
    assert slow.asked[-1] == "bars/a"


# The bar


def test_the_bar_is_the_one_entry_1_set_before_these_years_were_read() -> None:
    once = entry_1()["once"]
    assert (once["bar"], once["level"]) == (later_figures.BAR, later_figures.LEVEL)
    decided = made.days(later.FIRST, later.LAST)[59:]
    assert (len(decided), later_figures.LEVEL) == sample.ONCE
    assert decided[0] == date(2012, 7, 3)


@pytest.mark.parametrize(
    ("edge", "lost", "verdict"),
    [("0.4", 0, "pass"), ("0.39999", 0, "fail"), ("0.9", 4, "neither"), ("-1", 4, "neither")],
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
        replace(saved, events=events), "0" * 64, rehearsing.short_record()
    )
    assert figures["verdict"] == verdict
