"""The risk model: a strategy's `[risk]` section, tightened by the owner's hard caps.

The section holds each field of `core.Constraints` but the strategy's name.
`core.written_limits` reads it, so `ithildin bundle set` holds a new strategy to
the account's caps with the same reader.
A section looks like this, and its figures are made up.

    [risk]
    max_gross = 1000.00
    max_net = 900.00
    max_open_orders = 4
    loss_stop = 50.00
    moc_cutoff = 0

    [risk.max_order_qty]
    GLD = 10
    USO = 20

    [risk.max_position]
    GLD = 5
    USO = 10

A limit here is what the strategy was tested under, and a hard cap is what the
owner allows. `core.tighten` takes the tighter of each pair, so no limit
written here loosens a cap. `max_gross`, `max_net` and `loss_stop` are dollars,
`moc_cutoff` is minutes before the close, and the two tables are shares.

Every field is written, because an absent value never reads as a default (hard
limit 3). A section is refused, naming the strategy, the file and the field, on
each of these.

1. No `[risk]` section, or an empty one.
2. A field the section leaves out, or one this form does not have. `core`'s
   reader gives an empty table as absent.
3. A `max_order_qty` or a `max_position` that is no table, or one whose
   instruments are not exactly the ones the strategy trades.
4. A value `core.check_constraints` refuses, such as a negative one, a true or
   false, or an order size below the position it has to close.

An integer or a TOML float reads exactly, and a count is an integer alone. The
check runs at each decision, so a section it refuses halts the risk stage and
never the worker's start. `core`'s strategy reader refuses a number that is not
finite first, when the file is loaded.
"""

from __future__ import annotations

from ithildinruntime.core import (
    RISK_SECTION,
    Book,
    Constraints,
    HardCaps,
    Snapshot,
    StrategyConfig,
    StressRecords,
    Valuation,
    held,
    hold_to_record,
    mark,
    require_current,
    tighten,
    written_limits,
)

__all__ = ["SECTION", "LimitRisk"]

SECTION = RISK_SECTION


class LimitRisk:
    """One strategy's written limits, which implements `core.RiskModel`."""

    def __init__(self, strategy: StrategyConfig, records: StressRecords) -> None:
        self._strategy = strategy
        self._records = records

    def constraints(
        self, book: Book, snapshot: Snapshot, caps: HardCaps, valuation: Valuation
    ) -> Constraints:
        """The strategy's limits, tightened by the hard caps and the session's V.

        It halts on a V or a stress move the decision may not use, and on caps
        the stress records do not hold. It also halts on a book the snapshot
        cannot mark, because no limit in dollars can be read for a position or
        an open order with no price.
        """
        written = written_limits(self._strategy)
        owners = hold_to_record(written, caps, self._records)
        tightened = tighten(written, owners, valuation)
        require_current(owners, valuation, snapshot.decision_at)
        for instrument in held(book):
            mark(snapshot, instrument, valuation.session, snapshot.decision_at)
        return tightened
