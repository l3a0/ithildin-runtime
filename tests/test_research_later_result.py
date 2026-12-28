"""The tables and quoted figures of `docs/research-log.md`'s entry 2, for #922.

`later_figures.json` holds the figures the one test's command printed on 2026-12-28. The run
they come from is private, because it holds the vendor's prices, so nothing here works them out
again. These tests hold the log to that file, and the file to the written test and the list of
loads. No test holds what the entry says in words alone, such as that nothing was repeated, what
the earlier reads covered, and the two facts read by hand from the saved run. Every figure is
exploratory and in-sample.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from research.chan_bollinger import later, later_figures
from research.chan_bollinger.runs import STRATEGY
from research.chan_bollinger.tables import load, ratio, signed

from ithildinruntime.data.held_out import HELD_OUT, load_held_out

ROOT = Path(__file__).resolve().parents[1]
FIGURES_FILE = ROOT / "research/chan_bollinger/later_figures.json"
FIGURES = json.loads(FIGURES_FILE.read_text())
LOG = (ROOT / "docs/research-log.md").read_text(encoding="utf-8")
ENTRY = "\n## Entry 2: " + LOG.split("\n## Entry 2: ")[1].split("\n## Entry ")[0]
(LISTED,) = (row for row in load_held_out(HELD_OUT).loads if row.number == 1)
(WINDOW,) = (row for row in load_held_out(HELD_OUT).windows if row.name == "gld-uso-2012-2026")
# A mend of the figures moves this with the file, under a dated line in the written test.
PRINTED = "8c499bfc8cdcf9701da4e7fa34825de32953b393811b833f4dab2d0b2c9e827f"


def test_the_figures_are_the_ones_the_command_printed() -> None:
    """Nothing here can work them out again, so a digit too small to show in a table is pinned."""
    assert hashlib.sha256(FIGURES_FILE.read_bytes()).hexdigest() == PRINTED


@pytest.mark.parametrize("name", list(later_figures.tables(FIGURES)))
def test_the_entry_holds_each_table_as_the_figures_print_it(name: str) -> None:
    # The blank line after it is part of the match, so a row added below a table fails.
    assert "\n\n" + later_figures.tables(FIGURES)[name].strip() + "\n\n" in ENTRY + "\n"


def sentences() -> list[str]:
    f, d = FIGURES, FIGURES["decisions"]
    refused, stopped = d["not_made"].values()
    ((day, fund, *_),) = f["flags"]
    once = load()["once"]["passes"]
    return [
        "**The test failed.**",
        "below the bar, so the result is a fail.",
        f"from {WINDOW.first} to {WINDOW.last} were loaded once**, "
        f"on {LISTED.stored_at:%Y-%m-%d}, as load {LISTED.number}.",
        f"had a Sharpe ratio of {ratio(f['edge'])} after cost, against a bar of {ratio(f['bar'])}.",
        f"listed {f['earlier']['reads']} earlier reads when the test ran",
        f"{STRATEGY.sections['data']['lookback']} sessions of prices, "
        f"so the first is on {f['first']}.",
        f"a fail or neither, and a pass or a fail needed at least "
        f"{d['needed']:,} decisions made. The strategy made {d['made']:,} of "
        f"{f['sessions']:,}, and",
        f"interval runs from {ratio(f['interval'][0])} to {ratio(f['interval'][1])}.**",
        f"half the backtest's edge, {ratio(load()['backtest']['edge'] / 2)}. "
        f"It leaves out the backtest's own {ratio(load()['backtest']['edge'])}, whose interval, "
        f"{' to '.join(ratio(end) for end in load()['backtest']['interval'])}, overlaps this one.",
        "It holds zero, and it holds half the backtest's edge",
        f"with replacement {f['saved']['runs']:,} times, from the seed {f['saved']['seed']}.",
        f"no edge passes about {100 * once['blocks of 15']:.0f} percent of the time once",
        f"about {100 * once['drift kept']:.0f} percent if their drift of 2006 to 2012 came back, "
        f"and {100 * once['drift reversed']:.0f} percent if that drift reversed.",
        f"Before cost the ratio is {ratio(f['before_cost'])}, which is below the bar too.",
        f"fall was {signed(f['deepest_fall'])[:-1]} percent of G**, the ${later_figures.G:,}",
        f"{100 * load()['retiring']['limit']:.0f} percent of G at closing prices, "
        "would have switched the strategy off.",
        f"five best made {f['best_five']:.1f} times the whole result, so the other "
        f"{f['positions'] - 5} lost",
        f"risk gate refused {refused} decisions",
        f"On {({2: 'two'})[d['limit_cut']]} more sessions a limit cut the target",
        f"**The loss stop fired {({1: 'once'})[stopped]}.**",
        f"**One price was flagged**, {fund}'s close on {day},",
        f"on {f['gap_too_low']['GLD']:,} sessions for GLD and {f['gap_too_low']['USO']:,} for USO",
        f"`{f['saved']['commit']}`",
        f"`{f['saved']['sha256']}`",
    ]


@pytest.mark.parametrize("sentence", sentences())
def test_the_entry_quotes_the_figure(sentence: str) -> None:
    assert sentence in ENTRY


def test_what_the_entry_says_in_words_holds() -> None:
    """The figures behind claims the entry makes in words."""
    f, d = FIGURES, FIGURES["decisions"]
    assert (f["bar"], f["level"]) == (later_figures.BAR, later_figures.LEVEL)
    assert f["edge"] < f["before_cost"] < f["bar"] and d["made"] >= d["needed"]
    assert f["verdict"] == "fail" and not f["last_bar"]
    assert d["not_made"]["the loss stop fired"] == 1
    assert d["made"] + sum(d["not_made"].values()) == f["sessions"]
    low, high = f["interval"]
    half = load()["backtest"]["edge"] / 2
    assert low < 0 < half < high < 2 * half
    # Five positions made more than the whole result, so the rest lost.
    assert f["a_year"] > 0 and f["best_five"] > 1
    assert f["deepest_fall"] > load()["retiring"]["limit"]
    assert f["worked_out"] == {"commit": f["saved"]["commit"], "uncommitted": False}


def test_the_entry_and_the_written_test_agree_on_what_a_failure_leaves_open() -> None:
    written = (ROOT / later.TEST).read_text(encoding="utf-8")
    smallest = f"passes 4 times in 5 is a ratio of {ratio(load()['once']['smallest'])}."
    assert smallest in written and smallest in ENTRY
    assert "fails about 4 times in 10" in written and "fails about 4 times in 10" in ENTRY
    assert round(10 * (1 - load()["once"]["half"])) == 4


def test_the_entry_names_each_setting_an_earlier_read_set() -> None:
    settings = [name.removeprefix("chan_bollinger.") for name in FIGURES["earlier"]["settings"]]
    assert len(settings) == 8 and "Eight of the strategy's settings" in ENTRY
    assert [name for name in settings if f"`{name}`" not in ENTRY] == []


def test_every_figure_carries_its_label() -> None:
    assert FIGURES["label"] == later_figures.LABEL == "exploratory and in-sample"
    assert "**Every figure in this entry is exploratory and in-sample.**" in ENTRY
    titles = [line for line in ENTRY.splitlines() if line.startswith("**Table:**")]
    assert len(titles) == 5 and all(line.endswith(FIGURES["label"]) for line in titles)


def test_the_figures_come_from_the_load_the_list_holds() -> None:
    saved = FIGURES["saved"]
    assert (saved["load"], saved["load_sha256"]) == (
        "ithildin-runtime/held-out/loads/000001.json",
        LISTED.sha256,
    )
    assert (saved["seed"], saved["runs"]) == (later_figures.SEED, later_figures.RUNS)
    assert FIGURES["earlier"]["loads"] == 0


def test_the_runbook_and_the_decision_quote_the_same_run() -> None:
    """The runbook's SHA-256 is what a person checks the saved file against."""
    page = (ROOT / "docs/what-a-person-runs.md").read_text(encoding="utf-8")
    steps = page.split("\n#### Work the one test's figures out again\n")[1].split("\n#### ")[0]
    assert f"`{FIGURES['saved']['sha256']}`" in steps
    assert f"`{FIGURES['saved']['commit']}`" in steps
    design = (ROOT / "docs/design.md").read_text(encoding="utf-8")
    assert (
        f"whose Sharpe ratio after cost was {ratio(FIGURES['edge'])} against a bar of "
        f"{ratio(FIGURES['bar'])}, {FIGURES['label']} (" in design
    )
