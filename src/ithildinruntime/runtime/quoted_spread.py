"""The command that works out a strategy's gap terms from recorded quotes.

    python -m ithildinruntime.runtime.quoted_spread --lake FOLDER --strategy chan_bollinger \
        --from DATE --through DATE [--bundle FOLDER]

A gap term is what an order pays between the quote's midpoint and its fill.
The strategy's orders fill in the closing auction, and no such fill has been
recorded, so half the quoted spread at close−20 stands in for the gap. The
stand-in is assumed and never checked against a fill, so every figure this
prints is exploratory. It prints no price, only counts and shares of the
midpoint.

The figure holds only for a strategy that decides at close−20 and whose every
order fills in the closing auction, so a strategy whose `[execution]` section
holds anything but `order = "market_on_close"` is refused. The command does not
check the time a strategy decides at, so whoever runs it does.

It reads a folder that holds a copy of marketlake's lake, the one
`runtime.quote_refusals` reads, so it needs no credential. `--bundle` names the
folder of a strategy this repository does not hold, and `--strategy` then names one
of the folder's, as `runtime.given_bundle` says. How it works, in order.

1. **Each session is read once at close−20**, through `data.sealed.read_sealed`
   and at the maximum age and widest spread the strategy's own file writes, the
   read a decision takes on a sealed day.
2. **A session a decision would refuse counts for no instrument**, because no
   order follows a refused decision. `core.quote_faults` judges each quote, and
   what this prints counts the refusals by reason. A refused wide quote is left
   out of the average, so the figure describes only sessions a decision could
   trade in.
3. **Each instrument's figure is the mean, over the sessions left, of
   (ask − bid) ÷ (ask + bid)**, which is half the spread as a share of the
   midpoint. The mean is what many trades of equal dollars add up to, where a
   median would drop the wide sessions. The term to write is the mean rounded up
   to two significant digits.
4. **What a round trip costs** charges the terms the strategy's file already
   holds, fees and gap together, through `CostSchedule.estimate`. It buys and
   sells the strategy's gross dollars of each leg at each session's midpoint.
   The mean is printed as it is, not rounded up. A pair's cost lies between its
   legs' figures, however its gross is split.

A session the copy does not hold sealed, or holds damaged, stops the run. On any
refusal it writes one line to stderr, nothing to stdout, and exits nonzero.
docs/what-a-person-runs.md says when to run it.
"""

from __future__ import annotations

import argparse
import statistics
import sys
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import TextIO

from ithildinruntime.adapters import FolderBucket, SystemTimer, WallClock
from ithildinruntime.core import (
    BeforeClose,
    Bucket,
    Clock,
    CostSchedule,
    Halt,
    InstrumentId,
    Quote,
    StrategyConfig,
    load_sessions,
    midpoint,
    quote_faults,
)
from ithildinruntime.cost import LinearCostModel
from ithildinruntime.data import Mirror, SecurityMaster, load_quote_kinds
from ithildinruntime.data.reference import QuoteKinds
from ithildinruntime.data.sealed import read_sealed
from ithildinruntime.data.settings import data_settings
from ithildinruntime.portfolio import gross
from ithildinruntime.runtime.given_bundle import (
    CHECKOUT,
    add_bundle,
    kept_with,
    master_of,
    source_given,
)
from ithildinruntime.runtime.quote_refusals import (
    MISSING,
    Parser,
    check_held,
    one_line,
    placed,
    quote_reason,
    read_reason,
    session_day,
)

__all__ = ["DECISION", "Spreads", "half_spread", "main", "measure", "round_trip", "round_up"]

DECISION = BeforeClose(20)
# The fewest sessions a mean and its standard error are read from.
FEWEST = 2
# The one `[execution]` section this command serves. Its every order fills in the closing auction.
AT_THE_CLOSE = {"order": "market_on_close"}


@dataclass(frozen=True)
class Spreads:
    """Each counted session's quotes, and why each other session was refused."""

    first: date
    last: date
    quotes: Mapping[date, Mapping[InstrumentId, Quote]]
    # Each refused session's reasons, by their class.
    refused: Mapping[date, frozenset[str]]
    manifest: str

    def halves(self, instrument: InstrumentId) -> list[Decimal]:
        """Half the spread of each counted session, as a share of its midpoint."""
        return [half_spread(q[instrument]) for _, q in sorted(self.quotes.items())]


def half_spread(quote: Quote) -> Decimal:
    """Half the distance from bid to ask, as a share of their midpoint."""
    return (quote.ask - quote.bid) / 2 / midpoint(quote)


def round_up(value: Decimal, digits: int = 2) -> Decimal:
    """The value rounded up to this many significant digits, so a cost is never understated."""
    if value == 0:
        return Decimal(0)
    return value.quantize(Decimal(1).scaleb(value.adjusted() - digits + 1), ROUND_CEILING)


def measure(
    bucket: Bucket,
    mirror: Path,
    strategy: StrategyConfig,
    first: date,
    last: date,
    *,
    clock: Clock,
    master: SecurityMaster,
    kinds: QuoteKinds | None = None,
) -> Spreads:
    """Read each session's quotes at close−20 as a decision does on a sealed day, or a `Halt`."""
    if dict(strategy.section("execution")) != AT_THE_CLOSE:
        raise Halt(
            f'strategy {strategy.name} does not hold order = "market_on_close" alone under '
            "[execution], and half the spread at close−20 stands in only for a fill in the "
            "closing auction"
        )
    limits = data_settings([strategy]).quotes
    if set(limits) != set(strategy.instruments):
        raise Halt(f"strategy {strategy.name} writes no quote limits, so no decision reads a quote")
    table = load_sessions()
    at, _ = placed(table, first, last, DECISION)
    kinds = load_quote_kinds() if kinds is None else kinds
    held = Mirror(bucket, mirror)
    root = held.open()
    counted: dict[date, Mapping[InstrumentId, Quote]] = {}
    refused: dict[date, frozenset[str]] = {}
    try:
        for day, when in sorted(at.items()):
            check_held(held, root, day, strategy.instruments, master)
            read = read_sealed(
                held,
                root,
                table.session(day),
                when,
                limits,
                master=master,
                kinds=kinds,
                clock=clock,
                report=lambda: None,
            )
            reasons = {read_reason(fault) for fault in read.faults}
            for quote in read.quotes.values():
                reasons |= {quote_reason(fault) for fault in quote_faults(quote, when, when)}
            if not reasons and set(read.quotes) != set(strategy.instruments):
                reasons = {MISSING}
            if reasons:
                refused[day] = frozenset(reasons)
            else:
                counted[day] = read.quotes
    finally:
        root.remove()
    return Spreads(min(at), max(at), counted, refused, root.manifest.sha256)


def round_trip(
    schedule: CostSchedule, instrument: InstrumentId, dollars: Decimal, price: Decimal
) -> Decimal:
    """What buying and then selling these dollars at one price costs, as a share of them."""
    shares = dollars / price
    both = (schedule.estimate(instrument, side * shares, price) for side in (1, -1))
    return sum(both, Decimal(0)) / dollars


def render(found: Spreads, strategy: StrategyConfig, schedule: CostSchedule) -> str:
    n = len(found.quotes)
    if n < FEWEST:
        raise Halt(f"{n} sessions hold quotes a decision accepts, and a mean needs {FEWEST}")
    dollars = gross(strategy)
    reasons = Counter(r for day in found.refused.values() for r in day)
    said = "; ".join(f"{r}, {c}" for r, c in sorted(reasons.items())) or "none"
    lines = [
        f"## Half the quoted spread of {strategy.name}, {found.first} to {found.last}, exploratory",
        "",
        "Half the quoted spread at close−20 is an assumed stand-in for the gap from the "
        "midpoint to a fill in the closing auction, which no fill has measured. "
        f"{n} of {n + len(found.refused)} sessions are counted, those whose sealed quotes a "
        f"decision under {strategy.source} accepts. Sessions refused, by reason: {said}. The "
        f"manifest's SHA-256 is `{found.manifest}`.",
        "",
        "**Table:** Half the spread as a share of the midpoint, over the counted sessions, "
        "exploratory",
        "",
        "| Instrument | Mean | Standard error | The term to write, rounded up |",
        "| --- | --- | --- | --- |",
    ]
    for i in strategy.instruments:
        halves = found.halves(i)
        mean = statistics.mean(halves)
        error = statistics.stdev(halves) / Decimal(n).sqrt()
        lines.append(f"| {i} | {mean:.7f} | {error:.7f} | {round_up(mean):f} |")
    lines += [
        "",
        f"**Table:** What buying and selling {dollars} dollars of one leg costs under the terms "
        f"{strategy.source} holds, averaged over the counted sessions, exploratory",
        "",
        "| Instrument | Share of the dollars | Dollars |",
        "| --- | --- | --- |",
    ]
    for i in strategy.instruments:
        trips = [round_trip(schedule, i, dollars, midpoint(q[i])) for q in found.quotes.values()]
        share = statistics.mean(trips)
        lines.append(f"| {i} | {share:.7f} | {share * dollars:.2f} |")
    lines += ["", "A pair of these legs costs between the two, however its gross is split."]
    return "\n".join(lines) + "\n"


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = Parser(prog="quoted_spread", allow_abbrev=False)
    parser.add_argument("--lake", required=True, type=Path)
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--from", dest="first", required=True, type=session_day)
    parser.add_argument("--through", required=True, type=session_day)
    add_bundle(parser)
    return parser.parse_args(argv)


def main(
    argv: Sequence[str] | None = None,
    *,
    kinds: QuoteKinds | None = None,
    clock: Clock | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    hidden: dict[Path, str] = {CHECKOUT: "<checkout>"}
    try:
        given = _arguments(argv)
        lake = given.lake.absolute()
        hidden[lake] = "<lake>"
        source = source_given(given.bundle, hidden)
        (strategy,) = source.strategies([given.strategy])
        master = master_of(source)
        with tempfile.TemporaryDirectory() as folder:
            hidden[Path(folder)] = "<mirror>"
            found = measure(
                FolderBucket(lake),
                Path(folder),
                strategy,
                given.first,
                given.through,
                clock=clock or WallClock(SystemTimer(), servers=None),
                master=master,
                kinds=kinds,
            )
        schedule = LinearCostModel(strategy).stated()
        above = f"{kept}\n\n" if (kept := kept_with(source)) else ""
        print(above + render(found, strategy, schedule), end="", file=out or sys.stdout)
    except Exception as error:
        said = error.reason if isinstance(error, Halt) else f"{type(error).__name__}: {error}"
        print(f"quoted_spread: {one_line(said, hidden)}", file=err or sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
