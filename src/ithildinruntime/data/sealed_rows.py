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
2. **Every instrument's partition must be listed and linked.** A partition the
   manifest does not list, or whose download fails or differs from the
   manifest, is no answer of marketlake's, so the read gives `NotYet` naming
   each, and the command tries again at its next run. Each can pass on its own.
3. **Each instrument is read through `lake.loader.load_quotes`**, a minute at a
   time, as marketlake's README publishes under `### Which row is the newest`.
   - `used` is read at the minute of the quote's own `snap_ts`, and holds every
     row captured at the quote's `captured_at`.
   - `newest` and `late` come from a walk back from the decision's own minute,
     which goes on `cycles.BATCH` minutes past the first minute that holds a
     row captured by the cut, since a cycle can land after a later minute's.
   - A day the battery withholds is marketlake's answer, so it is stored as
     the instrument's reason, and so is any other error of the reader's.
4. **No check that the partition holds its equity close** is made, unlike a
   decision's sealed read, because a day whose close was lost is one the
   comparison matters on. No maximum age applies either.

Nothing here judges or compares. Every row is stored as received, every
column as text.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pyarrow as pa
from lake.loader import PartitionQuarantined, SnapAbsent, load_quotes

from ithildinruntime.core import (
    Halt,
    InstrumentId,
    Quote,
    SealedLeg,
    SealedRows,
    Session,
    Snapshot,
)

from .cycles import BATCH, CAPTURE_LAG, _instant, _received, _values
from .mirror import QUARANTINE, LakeRoot, Mirror, vintage_id
from .reference import SecurityMaster
from .sealed import minutes, partition_key

__all__ = ["NotYet", "read_sealed_rows"]

log = logging.getLogger(__name__)

_MINUTE = timedelta(minutes=1)

Row = Mapping[str, str | None]


@dataclass(frozen=True)
class NotYet:
    """No answer of marketlake's yet: why, and each partition key that is not listed or linked."""

    reasons: tuple[str, ...]
    never: tuple[str, ...]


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
    if unlisted := sorted(k for k in keys.values() if k not in root.entries):
        return NotYet(
            (f"the manifest does not list {', '.join(unlisted)}",),
            tuple(unlisted),
        )
    reasons, failed = [], []
    for key in sorted(set(keys.values())):
        try:
            mirror.partitions(root, [key])
        except Halt as halt:
            reasons.append(halt.reason)
            failed.append(key)
        except MemoryError:
            raise
        except Exception as error:
            log.error("data's link of %s failed", key, exc_info=error)
            reasons.append(f"{key} could not be linked: {type(error).__name__}")
            failed.append(key)
        finally:
            report()
    if failed:
        return NotYet(tuple(reasons), tuple(failed))
    for instrument, ticker in tickers.items():
        key = keys[instrument]
        reader = _Leg(root, session, ticker, key, snapshot.decision_at, report)
        legs[instrument] = reader.read(snapshot.quotes.get(instrument), root.files[key])
    ledger = root.files.get(QUARANTINE)
    return SealedRows(
        decision_at=snapshot.decision_at,
        day=day,
        quarantine=None if ledger is None else ledger.sha256,
        legs=dict(sorted(legs.items())),
        never=(),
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

    def read(self, quote: Quote | None, checked: Any) -> SealedLeg:
        partition = vintage_id(checked)
        try:
            used, absent = self._used(quote)
            newest, late = self._walk()
        except _Unread as unread:
            return SealedLeg(self._ticker, partition, None, None, (), (), str(unread))
        return SealedLeg(self._ticker, partition, used, absent, newest, late, None)

    def _used(self, quote: Quote | None) -> tuple[tuple[Row, ...] | None, str | None]:
        """The rows of the quote's capture in its own minute, and what `SnapAbsent` said."""
        if quote is None:
            return None, None
        stamp = _instant(quote.received.get("snap_ts"))
        if stamp is None:
            raise _Unread(
                f"the quote's snap_ts {quote.received.get('snap_ts')!r} is no time, so its "
                "minute cannot be read"
            )
        minute = stamp.replace(second=0, microsecond=0)
        try:
            rows = self._load(minute)
        except SnapAbsent as absent:
            return (), str(absent)
        at = quote.captured_at
        held = tuple(_received(r) for r in rows if _instant(r.get("fetch_end_ts")) == at)
        return held, None

    def _walk(self) -> tuple[tuple[Row, ...], tuple[Row, ...]]:
        """The rows at the newest instant by the cut, and those after it by the decision."""
        found: list[tuple[datetime, dict[str, Any]]] = []
        hit: int | None = None
        for n, minute in enumerate(minutes(self._session, self._at)):
            if hit is not None and n > hit + BATCH:
                break
            try:
                rows = self._load(datetime.fromisoformat(minute))
            except SnapAbsent:
                continue
            for row in rows:
                when = _instant(row.get("fetch_end_ts"))
                if when is None or when > self._at:
                    continue
                found.append((when, row))
                if when <= self._cut and hit is None:
                    hit = n
        newest = max((w for w, _ in found if w <= self._cut), default=None)
        return (
            tuple(_received(r) for w, r in found if w == newest),
            tuple(_received(r) for w, r in found if w > self._cut),
        )

    def _load(self, minute: datetime) -> Iterable[dict[str, Any]]:
        """Every row of one ticker the minute holds, or `SnapAbsent` where it holds no data row."""
        hhmm = (minute + self._session.utc_offset).strftime("%H:%M")
        where = f"{self._key} at {minute.isoformat()}"
        try:
            table = load_quotes(self._ticker, self._session.day, hhmm, lake_root=self._root.path)
            rows = _rows(table)
        except SnapAbsent as error:
            if error.unreadable:
                raise _Unread(
                    f"{where} has no data row, and {len(error.unreadable)} snap_ts values in "
                    "it cannot be read"
                ) from None
            raise
        except PartitionQuarantined as error:
            entries = ", ".join(repr(e) for e in error.entries)
            raise _Unread(f"{self._key} is quarantined in marketlake by {entries}") from None
        except MemoryError:
            raise
        except Exception as error:
            log.error("data's read of %s failed", where, exc_info=error)
            raise _Unread(f"{where} could not be read: {type(error).__name__}") from None
        finally:
            self._report()
        return [r for r in rows if r.get("ticker") == self._ticker]


def _rows(table: pa.Table) -> list[dict[str, Any]]:
    names = table.schema.names
    return [
        dict(zip(names, values, strict=True))
        for values in zip(*(_values(column) for column in table.columns), strict=True)
    ]
