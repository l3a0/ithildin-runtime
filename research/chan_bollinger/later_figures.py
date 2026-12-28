"""Every figure of the one test on later years, worked out from the file its run saved.

`later_years.md` lists them. Nothing here reads a price of the lake, so the figures can be
worked out again, and a mistake in this module costs no second load. `work_out` returns plain
numbers, and `tables` prints them.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import groupby
from typing import TYPE_CHECKING, Any

import numpy as np

from ithildinruntime.core import (
    CostKind,
    CostSchedule,
    Halt,
    InstrumentId,
    load_sessions,
    sharpe_ratio,
    strategy_result,
)
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.data.reference import load_master
from ithildinruntime.data.spikes import CONTRADICT
from ithildinruntime.data.splits import SplitRecord, SplitRow, load_splits
from research.chan_bollinger import engine
from research.chan_bollinger.luck import YEAR, cut, join, measure
from research.chan_bollinger.runs import LEGS, STRATEGY, G, Run
from research.chan_bollinger.tables import ratio, signed, table

if TYPE_CHECKING:
    from research.chan_bollinger.later import Saved

LABEL = "exploratory and in-sample"
# Entry 1's bar for this test and its level, and the least share of decisions made for a pass.
BAR, LEVEL = 0.40, 0.05
MADE = Decimal("0.95")
RUNS, SEED = 10_000, 922_001
HALF_CENT = Decimal("0.005")
GROSS = float(G)


def split_record() -> SplitRecord:
    return load_splits(master=load_master(), sessions=load_sessions())


def schedules(
    stated: CostSchedule,
    record: SplitRecord,
    as_of: Mapping[InstrumentId, date],
    sessions: Sequence[date],
) -> tuple[CostSchedule, dict[date, CostSchedule]]:
    """The costs charged from the first session on, and each schedule a split brings in.

    A file adjusted for a split counts its earlier shares in later ones, so before a split of
    one new share for eight old, one share in the file stands for eight that traded, and each
    rate per share is charged eight times over. A file dated before the split is not adjusted
    for it.
    """
    splits = {leg: _splits(record, as_of, leg) for leg in LEGS}

    def on(day: date) -> CostSchedule:
        terms = {}
        for leg in LEGS:
            real = _real_shares(splits[leg], day)
            terms[leg] = tuple(replace(t, per_share=t.per_share * real) for t in stated.terms[leg])
        return CostSchedule(terms)

    changes = sorted({row.first_session for rows in splits.values() for row in rows})
    # A split's first session is one of the span's, since the record names no other day.
    return on(sessions[0]), {d: on(d) for d in changes if sessions[0] < d <= sessions[-1]}


def _splits(
    record: SplitRecord, as_of: Mapping[InstrumentId, date], leg: InstrumentId
) -> list[SplitRow]:
    """The splits a leg's file is adjusted for."""
    always = datetime.max.replace(tzinfo=UTC)
    return [r for r in record.known(leg, always) if r.first_session <= as_of[leg]]


def _real_shares(splits: Sequence[SplitRow], day: date) -> Decimal:
    """How many shares traded on `day` for each one the file counts."""
    real = Decimal(1)
    for row in splits:
        if row.first_session > day:
            real *= Decimal(row.old_shares) / Decimal(row.new_shares)
    return real


def _refused(saved: Saved) -> set[tuple[date, InstrumentId]]:
    """Each bar that halted the decisions reading it, by its session and fund."""
    return {(f.session, f.leg) for f in saved.flagged if f.rule == CONTRADICT}


def _read_a_flag(saved: Saved) -> int:
    """The decisions that went on over a flagged price. A contradiction halts its own."""
    halted = {day for f in saved.flagged if f.rule == CONTRADICT for day in f.read_on}
    return len({day for f in saved.flagged for day in f.read_on} - halted)


def marks(saved: Saved) -> dict[date, dict[InstrumentId, Decimal]]:
    """Each session's closes, with the one before in place of a close the run refused.

    No order fills at a refused bar, so this moves a held position's gain or loss there to the
    next session, and no price that no trade produced decides the result.
    """
    refused = _refused(saved)
    found: dict[date, dict[InstrumentId, Decimal]] = {}
    last: dict[InstrumentId, Decimal] = {}
    for day in saved.closes:
        for leg, close in day.closes.items():
            if (day.session, leg) not in refused:
                last[leg] = close
        found[day.session] = {leg: last.get(leg, close) for leg, close in day.closes.items()}
    return found


def run_of(saved: Saved, record: SplitRecord) -> tuple[Run, dict[InstrumentId, float]]:
    """The saved run as Entry 1's code reads one, and each leg's average signed share of G."""
    if saved.config_hash != STRATEGY.config_hash:
        raise Halt("the strategy's file changed since the run, so its costs may not be the run's")
    days, closes = saved.sessions, marks(saved)
    first, later = schedules(LinearCostModel(STRATEGY).stated(), record, saved.as_of, days)
    result = strategy_result(
        saved.fills,
        closes,
        first,
        days[0],
        days[-1],
        held=saved.held,
        records=(),
        later=later,
    )
    table = load_sessions()
    traded: dict[date, Counter[InstrumentId]] = {day: Counter() for day in days}
    for fill in saved.fills:
        traded[table.opened_by(fill.at).day][fill.instrument] += fill.qty
    held = dict.fromkeys(LEGS, Decimal(0))
    before = closes[max(day for day in closes if day < days[0])]
    dollars, changes, ended = [], [], []
    for day in days:
        close = closes[day]
        dollars.append([float(held[i] * before[i]) for i in LEGS])
        changes.append([float(close[i] / before[i] - 1) for i in LEGS])
        for i in LEGS:
            held[i] += traded[day][i]
        ended.append([float(held[i] * close[i]) for i in LEGS])
        before = close
    run = Run(
        days,
        np.array(dollars),
        np.array(changes),
        np.array([float(d.before_cost) for d in result.days]),
        np.array([float(d.net) for d in result.days]),
        result,
    )
    if not np.allclose((run.dollars * run.changes).sum(axis=1), run.before, atol=1e-3):
        raise Halt("the shares held and the closes do not give the result of every session")
    exposure = np.array(ended).mean(axis=0) / GROSS
    return run, {leg: float(exposure[k]) for k, leg in enumerate(LEGS)}


def work_out(
    saved: Saved,
    sha256: str,
    worked: Mapping[str, Any],
    record: SplitRecord | None = None,
) -> dict[str, Any]:
    """Each figure the written test asks for, and which way the test went.

    `worked` names the code the figures came from, which a mend can leave apart from the run's.
    """
    record = record or split_record()
    run, exposure = run_of(saved, record)
    found = sharpe_ratio([d.net for d in run.result.days], G)
    sessions = len(saved.sessions)
    not_made = {e.session: e.kind for e in saved.events if e.kind in engine.NOT_MADE}
    made, needed = sessions - len(not_made), math.ceil(MADE * sessions)
    verdict = "fail" if found.ratio < BAR else "pass"
    return {
        "label": LABEL,
        "saved": {
            "sha256": sha256,
            "load": saved.load,
            "load_sha256": saved.load_sha256,
            "commit": saved.commit,
            "config_hash": saved.config_hash,
            "seed": SEED,
            "runs": RUNS,
        },
        "worked_out": dict(worked),
        "earlier": {
            "loads": saved.loads,
            "reads": saved.reads,
            "settings": list(saved.settings),
        },
        "first": saved.sessions[0].isoformat(),
        "last": saved.sessions[-1].isoformat(),
        "sessions": sessions,
        "verdict": verdict if made >= needed else "neither",
        "bar": BAR,
        "level": LEVEL,
        "decisions": {
            "made": made,
            "needed": needed,
            "not_made": dict(sorted(Counter(not_made.values()).items())),
            "limit_cut": len({e.session for e in saved.events if e.kind == engine.CUT}),
            "read_a_flag": _read_a_flag(saved),
        },
        "flags": _flags(saved, run),
        "gap_too_low": _gap_too_low(saved, record),
        "edge": found.ratio,
        "standard_error": found.standard_error,
        "a_year": float(run.net.mean() * YEAR / GROSS),
        **_intervals(run),
        "before_cost": sharpe_ratio([d.before_cost for d in run.result.days], G).ratio,
        "cost_a_year": float(run.cost.mean() * YEAR / GROSS),
        "deepest_fall": max(float(d.fall) for d in run.result.days) / GROSS,
        "longest_below_a_high": _longest(d.fall > 0 for d in run.result.days),
        **_positions(run),
        "exposure": {str(leg): share for leg, share in exposure.items()},
        "daily_change": {str(i): float(run.changes[:, k].mean()) for k, i in enumerate(LEGS)},
    }


def _flags(saved: Saved, run: Run) -> list[tuple[str, str, str, int, str]]:
    """Each flagged price by its session, fund, rule and field, and what of the run read it.

    A price itself is the vendor's, so the report never holds one.
    """
    table, refused = load_sessions(), _refused(saved)
    filled = {(table.opened_by(fill.at).day, fill.instrument) for fill in saved.fills}
    held = {
        (day, leg)
        for day, dollars in zip(run.sessions, run.dollars, strict=True)
        for leg, held in zip(LEGS, dollars, strict=True)
        if held
    }
    found = []
    for f in sorted(saved.flagged, key=lambda f: (f.session, f.leg, f.rule, f.field)):
        read = [
            word
            for word, on in (("a fill", filled), ("the position's value", held))
            if f.field == "close" and (f.session, f.leg) in on - refused
        ]
        used = " and ".join(read) or "neither"
        found.append(
            (f.session.isoformat(), str(f.leg), f"{f.rule}, {f.field}", len(f.read_on), used)
        )
    return found


def _gap_too_low(saved: Saved, record: SplitRecord) -> dict[str, int]:
    """The sessions on which half a cent a share is more than each leg's cost of the gap.

    A quoted spread is at least one cent, so on such a session the tracked cost is below half
    of the narrowest spread the market could have quoted.
    """
    stated, counts = LinearCostModel(STRATEGY).stated(), {}
    decided = {day: at for day, at in marks(saved).items() if day >= saved.sessions[0]}
    for leg in LEGS:
        charged = sum(t.per_dollar for t in stated.terms[leg] if t.kind is CostKind.GAP)
        splits = _splits(record, saved.as_of, leg)
        counts[str(leg)] = sum(
            charged * closes[leg] < HALF_CENT * _real_shares(splits, day)
            for day, closes in decided.items()
        )
    return counts


def _intervals(run: Run) -> dict[str, list[float] | None]:
    """Each 90 percent interval, from positions drawn with replacement as Entry 1 draws them."""
    pieces = cut(run) if run.result.positions else None
    if pieces is None or not len(pieces.starts):
        return {"interval": None, "a_year_interval": None}
    drawn = join(pieces, RUNS, SEED, sessions=len(run.sessions)).results
    ends = (0.05, 0.95)
    return {
        "interval": [float(q) for q in np.quantile(measure(drawn), ends)],
        "a_year_interval": [float(q * YEAR / GROSS) for q in np.quantile(drawn.mean(axis=1), ends)],
    }


def _positions(run: Run) -> dict[str, Any]:
    positions = run.result.positions
    net = np.array([float(p.net) for p in positions])
    won, lost = net[net > 0], net[net < 0]
    total = net.sum()
    return {
        "positions": len(net),
        "open_at_the_end": sum(p.closed is None for p in positions),
        "won": len(won),
        "average_win": float(won.mean() / GROSS) if len(won) else None,
        "average_loss": float(lost.mean() / GROSS) if len(lost) else None,
        # A share of a profit, so a run that lost has none.
        "best_five": float(np.sort(net)[-5:].sum() / total) if total > 0 else None,
        "longest_losing_streak": _longest(p.net < 0 for p in positions if p.closed is not None),
    }


def _longest(marks: Any) -> int:
    """The longest run of true marks."""
    return max((sum(1 for _ in run) for true, run in groupby(marks) if true), default=0)


# The report


def _or_none(value: float | None, places: int = 1) -> str:
    return "none" if value is None else signed(value, places)


def _range(pair: Sequence[float] | None, spell: Any) -> str:
    return "none" if pair is None else f"{spell(pair[0])} to {spell(pair[1])}"


def tables(f: Mapping[str, Any]) -> dict[str, str]:
    """The report's tables, each with the label every figure of this window carries."""
    d, e = f["decisions"], f["earlier"]
    says = {"pass": "Pass", "fail": "Fail", "neither": "Neither, because too few were made"}
    kinds = [(f"Not made: {kind}", count) for kind, count in d["not_made"].items()]
    return {
        "verdict": table(
            f"The one test on {f['first']} to {f['last']}, {f['label']}",
            ("What", "Figure"),
            [
                ("Outcome", says[f["verdict"]]),
                ("Sharpe ratio after cost", ratio(f["edge"])),
                ("Bar", ratio(f["bar"])),
                ("Decisions made", f"{d['made']:,} of {f['sessions']:,}"),
                ("Decisions a pass needs", f"{d['needed']:,}"),
                ("Earlier loads of these years", e["loads"]),
                ("Earlier reads listed", e["reads"]),
                ("Settings that came from one", len(e["settings"])),
            ],
        ),
        "result": table(
            f"What the strategy made and lost, {f['label']}",
            ("What", "Figure"),
            [
                ("Standard error of the ratio", ratio(f["standard_error"])),
                ("90 percent interval of the ratio", _range(f["interval"], ratio)),
                ("Sharpe ratio before cost", ratio(f["before_cost"])),
                ("Net result a year, of G", signed(f["a_year"])),
                ("90 percent interval of that", _range(f["a_year_interval"], signed)),
                ("Costs a year, of G", signed(f["cost_a_year"])),
                ("Deepest fall, of G", signed(f["deepest_fall"])),
                ("Longest time below an earlier high", f"{f['longest_below_a_high']:,} sessions"),
                ("Positions", f["positions"]),
                ("Positions open as the span ends", f["open_at_the_end"]),
                ("Positions that won", f["won"]),
                ("Average win, of G", _or_none(f["average_win"], 2)),
                ("Average loss, of G", _or_none(f["average_loss"], 2)),
                ("Best five, of the whole profit", _or_none(f["best_five"], 0)),
                ("Longest losing streak", f"{f['longest_losing_streak']} positions"),
            ],
        ),
        "legs": table(
            f"Each leg's average exposure and average daily change, {f['label']}",
            ("Leg", "Average signed exposure, of G", "Average daily change"),
            [
                (leg, signed(share), signed(f["daily_change"][leg], 3))
                for leg, share in f["exposure"].items()
            ],
        ),
        "decisions": table(
            f"The sessions on which the strategy did not simply trade, {f['label']}",
            ("What happened", "Sessions"),
            [
                *kinds,
                ("Made, on a target a limit cut", d["limit_cut"]),
                ("Made while a price it read was flagged", d["read_a_flag"]),
                *(
                    (f"Had a {leg} spread that cost more than was charged", f"{count:,}")
                    for leg, count in f["gap_too_low"].items()
                ),
            ],
        ),
        "flags": table(
            f"Each price that was flagged, {f['label']}",
            ("Session", "Fund", "Rule and price", "Decisions it was flagged in", "What used it"),
            f["flags"] or [("none",) * 5],
        ),
    }
