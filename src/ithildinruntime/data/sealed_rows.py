"""The sealed rows of each quote a provisional snapshot used, read once marketlake seals the day.

A decision before the seal trades on quotes marketlake's validation has not
seen. Monitoring compares each with its sealed row once the day is sealed, as
docs/architecture/03-context-and-scope.md's `##### Who reads and who compares
after the seal` says, and data is the one reader of marketlake. So data reads
the sealed rows and `runtime.sealed_rows` stores them. How one snapshot is read,
in order.

1. **Its instruments are its own**, every one in its `status` or its `quotes`,
   each by the ticker the security master gives for its day, so no settings are
   built and a table that changed since drops no quote.
2. **Every instrument's partition must be listed and linked**, through
   `data.sealed.link_partition`, the link a decision's sealed read makes. A
   partition the manifest does not list, or whose download fails or differs
   from the manifest, is no answer of marketlake's, so the read gives `NotYet`
   naming each and why, and the command tries again at its next run.
3. **Each instrument is read a minute at a time** through
   `data.sealed.load_minute`, cut through `data.sealed.captured`, and checked
   through `data.sealed.held_by` and `data.cycles.check_columns`, the four a
   decision's sealed read takes, as
   marketlake's README publishes under `### Which row is the newest`.
   - `used` is read at the minute of the quote's own `snap_ts`, and holds every
     row captured at the quote's `captured_at`.
   - `newest` and `late` come from a walk back from the decision's own minute,
     which goes on `cycles.BATCH` minutes past the first minute that holds a
     row captured by the cut, since a cycle can land after a later minute's.
   - Anything the decision's read would fault on, such as a day the battery
     withholds, a row of another ticker or a data row whose `fetch_end_ts`
     names no instant, is stored as the instrument's reason, so no row leaves
     the record unremarked.
4. **No check that the partition holds its equity close** is made, unlike a
   decision's sealed read, because a day whose close was lost is one the
   comparison matters on. No maximum age applies either.

Nothing here judges or compares. Every row is stored as received, every
column as text.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from lake.loader import NoSpotClose, SnapAbsent

from ithildinruntime.core import (
    Halt,
    InstrumentId,
    Quote,
    SealedLeg,
    SealedRows,
    Session,
    Snapshot,
)

from .cycles import BATCH, CAPTURE_LAG, Fault, check_columns, instant, received, table_rows
from .mirror import QUARANTINE, LakeRoot, Mirror
from .reference import SecurityMaster
from .sealed import captured, held_by, link_partition, load_minute, minutes, partition_key

__all__ = ["NotYet", "read_sealed_rows"]

Row = Mapping[str, str | None]


@dataclass(frozen=True)
class NotYet:
    """No answer of marketlake's yet: why, and each partition key not listed or not linked.

    `unread` is true where a listed partition's download failed or differed from
    the manifest, which the runtime's own access can cause, and false where the
    manifest does not list a partition.
    """

    reasons: tuple[str, ...]
    never: tuple[str, ...]
    unread: bool = False


def read_sealed_rows(
    mirror: Mirror,
    root: LakeRoot,
    snapshot: Snapshot,
    session: Session,
    master: SecurityMaster,
    report: Callable[[], None] = lambda: None,
) -> SealedRows | NotYet:
    """marketlake's answer for each instrument `snapshot` read, or `NotYet` where it has none."""
    day = session.day
    instruments = sorted(set(snapshot.status) | set(snapshot.quotes))
    tickers: dict[InstrumentId, str] = {}
    legs: dict[InstrumentId, SealedLeg] = {}
    for instrument in instruments:
        try:
            tickers[instrument] = master.ticker(instrument, day)
        except Halt as halt:
            legs[instrument] = SealedLeg(None, None, None, None, (), (), halt.reason)
    keys = {i: partition_key(t, day) for i, t in tickers.items()}
    if unlisted := sorted({k for k in keys.values() if k not in root.entries}):
        names = ", ".join(sorted(tickers.values()))
        said = f"the manifest does not list {', '.join(unlisted)}, so none of {names} is read"
        return NotYet((said,), tuple(unlisted))
    linked: dict[str, str] = {}
    reasons, failed = [], []
    for key in sorted(set(keys.values())):
        try:
            linked[key] = link_partition(mirror, root, key, report)
        except Fault as fault:
            reasons.append(str(fault))
            failed.append(key)
    if failed:
        return NotYet(tuple(reasons), tuple(failed), unread=True)
    for instrument, ticker in tickers.items():
        key = keys[instrument]
        leg = _Leg(root, session, ticker, key, snapshot.decision_at, report)
        legs[instrument] = leg.read(snapshot.quotes.get(instrument), linked[key])
    ledger = root.files.get(QUARANTINE)
    return SealedRows(
        decision_at=snapshot.decision_at,
        day=day,
        quarantine=None if ledger is None else ledger.sha256,
        legs=dict(sorted(legs.items())),
        never=(),
        why=(),
        manifest=None,
    )


class _Unread(Exception):
    """Why nothing could be read of one instrument."""


class _Leg:
    """One instrument's reads of its sealed partition."""

    def __init__(
        self,
        root: LakeRoot,
        session: Session,
        ticker: str,
        key: str,
        at: datetime,
        report: Callable[[], None],
    ) -> None:
        self._root = root
        self._session = session
        self._ticker = ticker
        self._key = key
        self._at = at
        self._cut = at - CAPTURE_LAG
        self._report = report

    def read(self, quote: Quote | None, partition: str) -> SealedLeg:
        try:
            used, absent = self._used(quote)
            newest, late = self._walk()
        except (Fault, _Unread) as unread:
            return SealedLeg(self._ticker, partition, None, None, (), (), str(unread))
        return SealedLeg(self._ticker, partition, used, absent, newest, late, None)

    def _used(self, quote: Quote | None) -> tuple[tuple[Row, ...] | None, str | None]:
        """The rows of the quote's capture in its own minute, and what `SnapAbsent` said."""
        if quote is None:
            return None, None
        stamp = instant(quote.received.get("snap_ts"))
        if stamp is None:
            raise _Unread(
                f"the quote's snap_ts {quote.received.get('snap_ts')!r} is no time, so its "
                "minute cannot be read"
            )
        minute = stamp.replace(second=0, microsecond=0).isoformat()
        try:
            rows = self._load(minute, self._at)
        except SnapAbsent as absent:
            return (), str(absent)
        at = quote.captured_at
        return tuple(received(r) for r in rows if instant(r.get("fetch_end_ts")) == at), None

    def _walk(self) -> tuple[tuple[Row, ...], tuple[Row, ...]]:
        """The rows at the newest instant by the cut, and those after it by the decision."""
        by_cut: list[tuple[datetime, dict[str, Any]]] = []
        after: list[dict[str, Any]] = []
        hit: int | None = None
        for n, minute in enumerate(minutes(self._session, self._at)):
            if hit is not None and n > hit + BATCH:
                break
            try:
                rows = self._load(minute, self._at)
            except SnapAbsent:
                continue
            for row in rows:
                when = instant(row.get("fetch_end_ts"))
                if when is None:  # _load names such a row first, so this stands guard alone.
                    raise _Unread(f"{self._key} holds a fetch_end_ts this read cannot place")
                if when <= self._cut:
                    by_cut.append((when, row))
                    if hit is None:
                        hit = n
                else:
                    after.append(row)
        newest = max((w for w, _ in by_cut), default=None)
        return (
            tuple(received(r) for w, r in by_cut if w == newest),
            tuple(received(r) for r in after),
        )

    def _load(self, minute: str, by: datetime) -> list[dict[str, Any]]:
        """Every row the minute holds captured by `by`, or `SnapAbsent` where it holds no data row.

        Each fault of the decision's own read is a `Fault`, and so is a
        `NoSpotClose`, which no read of a minute expects.
        """
        where = f"at {minute}"
        try:
            table = load_minute(self._root, self._session, self._ticker, self._key, minute, where)
        except NoSpotClose as error:
            raise _Unread(
                f"{self._key} could not be read {where}: {type(error).__name__}"
            ) from None
        finally:
            self._report()
        kept = captured(table, by, self._key, where)
        # The decision's read checks columns before the ticker, so this names the same fault first.
        check_columns(kept, f"{self._ticker} on {self._session.day.isoformat()}")
        held_by(kept, self._ticker, self._key, where)
        rows = table_rows(kept)
        if any(instant(r.get("fetch_end_ts")) is None for r in rows):
            # marketlake's cut placed the row, and this read cannot, so it is named, not dropped.
            raise _Unread(f"{self._key} holds a fetch_end_ts this read cannot place {where}")
        return rows
