"""The data types the workers pass to each other.

docs/architecture/05-building-blocks.md's `### The data the workers pass`
draws them. Each is a frozen dataclass, so a module cannot change a snapshot
or a book another module reads. A mapping field is typed `Mapping` and a list
field `tuple`, and each is made read-only when the record is built.

No field holds a float. Every price, quantity, amount and statistic is a
`Decimal` that declares its places through `Annotated[Decimal, Places(n)]`.
A field's places never shrink in a later release. A module issue may change a
field its own module owns, and where #22 and that issue disagree, the module
issue wins.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, ClassVar, NewType

from .codec import CodecError, Places, decode, encode
from .exact import rounded, worth
from .halt import Halt
from .names import is_name, is_sha256

__all__ = [
    "AccountRead",
    "AccountSettings",
    "AfterClose",
    "Ack",
    "Bar",
    "BarStatus",
    "Basket",
    "BlobHeader",
    "BlobRef",
    "Book",
    "BrokerOrder",
    "BrokerRecord",
    "BrokerState",
    "BucketObject",
    "CashRead",
    "ClockRead",
    "ClockReading",
    "Constraints",
    "Correction",
    "CostKind",
    "CostSchedule",
    "CostSide",
    "CostTerm",
    "DecisionResult",
    "Fill",
    "FillBasis",
    "FillsRead",
    "Forecast",
    "ForecastSet",
    "FoundOrder",
    "OrderLookup",
    "GateInputs",
    "HaltRecord",
    "HardCaps",
    "HEARTBEAT_FORMAT",
    "Heartbeat",
    "SwitchPosition",
    "read_heartbeat",
    "Instrument",
    "InstrumentId",
    "JournalAck",
    "JournalEntry",
    "Lease",
    "Limit",
    "LossReading",
    "Mode",
    "Money",
    "OrderEntry",
    "OrderIntent",
    "OrderRecord",
    "OrderState",
    "OrderType",
    "OrdersRead",
    "Outcome",
    "PastLimit",
    "BundlePlan",
    "Plan",
    "PlannedClose",
    "PingEntry",
    "PlanDecision",
    "PositionsRead",
    "Price",
    "Quantity",
    "Quote",
    "READ_LIMIT",
    "RecordKind",
    "Rate",
    "ReceivedPage",
    "RecordsRead",
    "RestartRecord",
    "Segment",
    "Remainder",
    "SealedLeg",
    "SealedRows",
    "SendOutcome",
    "SentOrder",
    "Signal",
    "Sizing",
    "PairCover",
    "Snapshot",
    "SpikeFlag",
    "SplitRow",
    "SplitsRead",
    "Statistic",
    "StopState",
    "StrategyEnd",
    "StrategySent",
    "StoredBlob",
    "TargetPortfolio",
    "TimeAnswer",
    "TimeInForce",
    "Valuation",
    "Verdict",
    "adjusted_for",
    "not_adjusted_for",
]

InstrumentId = NewType("InstrumentId", str)

# The places each kind of decimal declares, which never shrink in a later
# release. tests/test_core_types.py pins each one.
# - A price carries four, the finest tick US equities quote below a dollar.
# - A quantity carries nine, because Alpaca takes fractional shares to nine.
# - An amount of money carries four, so a sub-cent fee survives.
# - A rate per share or per dollar and a statistic carry eight, for a hedge
#   ratio or a fee rate finer than a cent.
_MONEY_PLACES = 4
Price = Annotated[Decimal, Places(4)]
Quantity = Annotated[Decimal, Places(9)]
Money = Annotated[Decimal, Places(_MONEY_PLACES)]
Rate = Annotated[Decimal, Places(8)]
Statistic = Annotated[Decimal, Places(8)]

# The 48 bytes of a time server's reply, as hex.
_REPLY = re.compile(r"[0-9a-f]{96}")


def _freeze(value: object) -> object:
    if isinstance(value, MappingProxyType):
        return value
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze(v) for v in value)
    return value


class _Record:
    """Makes every mapping and list in a record read-only once it is built."""

    def __post_init__(self) -> None:
        for f in dataclasses.fields(self):  # type: ignore[arg-type]
            object.__setattr__(self, f.name, _freeze(getattr(self, f.name)))


class BarStatus(StrEnum):
    """What Data says of an instrument's bar.

    A bar is stale when it is any session behind the newest one ended by the
    decision, a written lag of 0 sessions. A decision at close−20 reads the bar
    of the session before and one at the close reads that session's own, so any
    lag is a session that should be there and is not. A captured bar arrives
    after its close, so on captured bars a decision at the close halts as stale.
    """

    FRESH = "fresh"
    MISSING = "missing"
    STALE = "stale"


class Mode(StrEnum):
    BACKTEST = "backtest"
    SHADOW = "shadow"
    PAPER = "paper"
    LIVE = "live"


@dataclass(frozen=True)
class Instrument(_Record):
    id: InstrumentId
    symbol: str


@dataclass(frozen=True)
class Bar(_Record):
    """A bar, with where it came from, when it closed and when it could be known.

    #5 owns this type. Each price stays as received, and `excess_places` names
    each price field whose received value carries more places than `Price`
    declares, which is kept rather than rounded.

    - `volume` is `None` where marketlake holds none, as on both Chan vintages.
    - `fetched` and `fetched_end` are marketlake's `fetch_ts` and `fetch_end_ts`
      as received, each beside its UTC instant, and `None` where marketlake
      holds none, as on the Chan vintages and the Yahoo files.
    - `knowable_at` is the time the bar could first have been known. For a
      captured bar it is `fetched_end_at`, when the response landed, the
      earliest moment the platform could have held it. For an imported bar it
      is `end`, because
      a vintage records only `source_as_of`, the date its source recorded the
      whole series, so a bar of a vintage recorded after its sessions can carry
      corrections made up to that date.
    - `source` and `source_as_of` are marketlake's own fields for an imported
      row, and `None` on a captured one.
    - `price_kind`, `venues`, `delay` and `volume_counted` come from the data
      module's price-kind contract when the bar is read, and read `unstated`
      where the contract states nothing.
    - `vintage_id` names the partition the bar was read from by its path, its
      SHA-256 in marketlake's manifest and the bucket's version of it.
    - `first_seen` is the time the data worker read the bar.
    """

    instrument: InstrumentId
    session: date
    open: Price
    high: Price
    low: Price
    close: Price
    volume: int | None
    basis: str
    origin: str
    vintage_id: str
    end: datetime
    interval: str
    first_seen: datetime
    fetched: str | None
    fetched_at: datetime | None
    fetched_end: str | None
    fetched_end_at: datetime | None
    knowable_at: datetime
    source: str | None
    source_as_of: date | None
    price_kind: str
    venues: str
    delay: str
    volume_counted: str
    excess_places: tuple[str, ...]


@dataclass(frozen=True)
class SpikeFlag(_Record):
    """A price the data module flags as wrong, beside the price it was judged against.

    The price stays in its bar or its quote as received. `rule` names the check that
    flagged it, and `note` says what the check could not weigh, such as a
    volume the bar does not carry.
    """

    session: date
    field: str
    price: Price
    against: Price
    rule: str
    note: str


@dataclass(frozen=True)
class Quote(_Record):
    """One instrument's quote as a capture cycle recorded it, with the maxima it was read under.

    Data fills it from one row of marketlake's, and `core.quote_faults` judges
    it. Nothing here is judged.

    - `bid`, `ask` and `last` stay as received, and are `None` where the row
      held null, a value that is not finite, or one past the codec's digits.
      `excess_places` names each that carries more places than `Price` declares.
    - `volume` is `None` where the row held null or a count past the codec's.
    - `bid_at`, `ask_at` and `last_at` are the UTC instants of the vendor's own
      stamp on each price, and `None` where a stamp is null or no instant.
    - `fetched_at` is when the request went out and `captured_at` when its
      response landed, both by the capture host's clock. Every quote of one
      cycle shares one `captured_at`.
    - `realtime` is the vendor's flag and `status` its security status.
    - `price_kind`, which is the bid's and the ask's, `last_kind`, `venues`,
      `volume_counted` and `normal_status` come from the data module's
      quote-kind contract when the quote is read, and read `unstated` where the
      contract states nothing.
    - `max_age`, in seconds, and `max_spread_share`, as a share of the
      midpoint, are the maxima its strategies write, or `None` where none does.
    - `received` holds every column of the row by name, as text, a float as its
      `repr` and a null as `None`.
    """

    instrument: InstrumentId
    bid: Price | None
    ask: Price | None
    last: Price | None
    volume: int | None
    bid_at: datetime | None
    ask_at: datetime | None
    last_at: datetime | None
    fetched_at: datetime | None
    captured_at: datetime
    realtime: bool | None
    status: str | None
    price_kind: str
    last_kind: str
    venues: str
    volume_counted: str
    normal_status: str
    max_age: int | None
    max_spread_share: Statistic | None
    received: Mapping[str, str | None]
    excess_places: tuple[str, ...]


@dataclass(frozen=True)
class Segment(_Record):
    """One capture segment a decision opened: its lake-relative key, version and SHA-256.

    `sha256` is the digest the bucket stored with that version, which
    marketlake's reader checked the download against.
    """

    key: str
    version: str
    sha256: str


@dataclass(frozen=True)
class TimeAnswer(_Record):
    """What one time server's last answer says of the machine's clock, in whole microseconds.

    - `server` is the configured name.
    - `offset_us` is the machine's clock less the server's, so a slow clock
      reads negative, and `error_us` is how far off that can be.
    - `age_us` is the time since the exchange began.
    - `received` is the reply's 48 bytes as hex.
    - `failed` is why the newest ask to end failed, not empty, or `None` when it
      did not.

    The four from `offset_us` to `received` are all `None` where the server has
    given no answer yet.
    """

    server: str
    offset_us: int | None
    error_us: int | None
    age_us: int | None
    received: str | None
    failed: str | None

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.server, str) or not self.server:
            raise ValueError("a time answer names its server")
        if self.failed is not None and (not isinstance(self.failed, str) or not self.failed):
            raise ValueError("a time answer's failure is text")
        measured = (self.offset_us, self.error_us, self.age_us)
        if all(v is None for v in (*measured, self.received)):
            return
        if any(type(v) is not int for v in measured):
            raise ValueError(f"{measured} are not all whole microseconds")
        if self.error_us < 0 or self.age_us < 0:  # type: ignore[operator]
            raise ValueError("a time answer's error and age are 0 or more")
        if not isinstance(self.received, str) or not _REPLY.fullmatch(self.received):
            raise ValueError("a time answer holds the 48 bytes it was read from, as hex")


@dataclass(frozen=True)
class ClockReading(_Record):
    """The machine's clock against each time server, at `read_at`.

    `answers` is `None` where nothing measured the clock, which is a history
    clock or a wall clock built with no servers, and otherwise holds two servers
    or more.
    """

    read_at: datetime
    answers: tuple[TimeAnswer, ...] | None

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.read_at, datetime) or self.read_at.utcoffset() != timedelta(0):
            raise ValueError("a clock is read at a UTC time")
        if self.answers is None:
            return
        if not isinstance(self.answers, tuple) or len(self.answers) < 2:
            raise ValueError("a clock reading holds two time servers' answers or more")
        if any(type(a) is not TimeAnswer for a in self.answers):
            raise ValueError("a clock reading holds time answers")
        if len({a.server for a in self.answers}) != len(self.answers):
            raise ValueError("a clock reading holds one answer of each server")


@dataclass(frozen=True)
class SplitRow(_Record):
    """One row of data/splits.csv, or of a strategy bundle's own rows, as a decision read it.

    `kind` is `split`, `covered` or `withdrawn`. `new_shares`, `old_shares` and
    `known_at` are set on a split row alone, and `last_session` on a covered row
    alone. `line` is the row's line in its file, counting from 1, and a
    bundle's row names its file at the start of `read_from`.
    """

    added: date
    kind: str
    instrument: InstrumentId
    first_session: date
    last_session: date | None
    new_shares: int | None
    old_shares: int | None
    known_at: datetime | None
    read_from: str
    line: int


@dataclass(frozen=True)
class PairCover(_Record):
    """What covered one pair of consecutive sessions of one instrument in a decision's read.

    - `covered` is the covered row whose span holds both sessions, or `None`.
    - `source` is `quote` for the decision's own quote, `sealed` for the sealed
      day of the later session, or `None` where no quote was read for the pair.
    - `partition` and `partition_sha256` name the sealed day read, and are
      `None` otherwise.
    - `close_prices` holds each distinct `close_price` the quote states, as
      received, so two of them halt on the first read and on a redelivery.
    - `close_kind` is what data/quote_kinds.csv states of `close_price` on the
      later session, or `unstated`.
    - `fault` is why the sealed day could not be read, or `None`.
    """

    instrument: InstrumentId
    earlier: date
    later: date
    covered: SplitRow | None
    source: str | None
    partition: str | None
    partition_sha256: str | None
    close_prices: tuple[str, ...]
    close_kind: str
    fault: str | None


@dataclass(frozen=True)
class SplitsRead(_Record):
    """What a decision read of data/splits.csv, and what covered each pair it checked.

    - `sha256` is of the file's bytes as read, or where a strategy bundle adds rows, over
      that hash and the hash of the bundle's own file.
    - `rows` maps each instrument the decision reads to every split row known
      by the decision, after withdrawals and corrections, by first session.
    - `covered_from` maps an instrument to the first session of its earliest
      covered row, where it has one. That row starts on the instrument's first
      captured bar, or on the last session of Schwab's import before it, as
      tests/test_data_files.py pins, so a split before it falls before the
      platform held any captured bar of the instrument.
    - `pairs` holds what covered each pair the read checked, in order.
    """

    sha256: str
    rows: Mapping[InstrumentId, tuple[SplitRow, ...]]
    covered_from: Mapping[InstrumentId, date]
    pairs: tuple[PairCover, ...]


def adjusted_for(bar: Bar, first_session: date) -> bool:
    """Whether a bar sits on a series already adjusted for a split of that first session.

    That is an adjusted series whose source adjusted it on or after the split's
    first session. A raw bar is as traded, so it is adjusted for no split.
    """
    return (
        bar.basis == "adjusted"
        and bar.source_as_of is not None
        and bar.source_as_of >= first_session
    )


def not_adjusted_for(bar: Bar, first_session: date, covered_from: date | None) -> bool:
    """Whether a bar a decision reads leaves a split of that first session unaccounted for.

    A series its source adjusted for the split accounts for it. A raw bar
    before the split does not. A raw bar on or after it is on the new scale,
    which a book or a share cap written before the split is not, so it
    accounts for the split only where the split falls before `covered_from`,
    the first session of the instrument's earliest covered row, before which
    the platform held no captured bar of it. With no covered row, nothing
    says so, and the bar does not. data/splits.py halts on such a bar from the
    split's first session, and risk/gate.py refuses an order that adds on one
    up to and on it.
    """
    if adjusted_for(bar, first_session):
        return False
    if bar.basis != "raw" or bar.session < first_session:
        return True
    return covered_from is None or first_session >= covered_from


@dataclass(frozen=True)
class Snapshot(_Record):
    """The bars and quotes one decision read, with each instrument's status.

    `flags` holds each flagged instrument's spike flags, beside prices that
    stay as received. `ledgers` maps each marketlake ledger the read relied
    on, by its key in the lake, to the SHA-256 of the bytes read, and keeps no
    row of it.

    - `provisional` is true exactly when the decision read capture segments,
      whatever they held, because marketlake had not sealed the day.
    - `segments` names each segment opened, and `partitions` each sealed quotes
      partition linked, by its vintage id, sorted.
    - `rows` maps an instrument to every row the cut 15 seconds before the
      decision kept that is not its quote's own, in the form of `Quote.received`.
    - `faults` holds each reason the read of the quotes failed, in order.
    - `quotes_read_at` is the data worker's clock after the last answer of the
      read of the quotes, and `None` exactly when the decision read none.
    - `clock` is the reading of the machine's clock, taken after the last answer
      the read waited on, which `core.clock_faults` judges.
    - `splits` is what the decision read of data/splits.csv and what covered
      each pair of sessions its checks read, which `data.splits` states.
    """

    decision_at: datetime
    bars: Mapping[InstrumentId, Mapping[str, tuple[Bar, ...]]]
    quotes: Mapping[InstrumentId, Quote]
    status: Mapping[InstrumentId, BarStatus]
    provisional: bool
    flags: Mapping[InstrumentId, tuple[SpikeFlag, ...]]
    segments: tuple[Segment, ...]
    partitions: tuple[str, ...]
    ledgers: Mapping[str, str]
    rows: Mapping[InstrumentId, tuple[Mapping[str, str | None], ...]]
    faults: tuple[str, ...]
    quotes_read_at: datetime | None
    clock: ClockReading
    splits: SplitsRead

    def __post_init__(self) -> None:
        super().__post_init__()
        for instrument, quote in self.quotes.items():
            if quote.instrument != instrument:
                raise ValueError(f"a {quote.instrument} quote is filed under {instrument}")
        # A spread priced across two captures is a price nobody saw.
        if len(captures := {quote.captured_at for quote in self.quotes.values()}) > 1:
            named = ", ".join(sorted(at.isoformat() for at in captures))
            raise ValueError(f"a snapshot's quotes are of one capture, not of {named}")
        if self.provisional and self.partitions:
            raise ValueError("a provisional snapshot names no sealed partition")
        if self.segments and not self.provisional:
            raise ValueError("a snapshot that names a segment is provisional")
        if self.quotes_read_at is None and (self.provisional or self.partitions):
            raise ValueError("a snapshot that read quotes has quotes_read_at None")
        for instrument, by_interval in self.bars.items():
            for interval, bars in by_interval.items():
                for bar in bars:
                    if bar.instrument != instrument or bar.interval != interval:
                        raise ValueError(
                            f"a {bar.instrument} {bar.interval} bar is filed under "
                            f"{instrument} {interval}"
                        )

    def require_fresh(self, needed: Mapping[InstrumentId, Collection[str]]) -> None:
        """Raise `Halt` unless every bar the caller needs is present and fresh.

        `bars` maps each instrument to its bars by interval, so a daily bar and
        minute bars of one instrument sit side by side. The caller names each
        instrument it needs and the intervals it reads of it, such as
        `{USO: ["1d"]}`. A needed instrument or interval Data left out of the
        snapshot halts, rather than reading as nothing to trade. Every other
        instrument the snapshot holds must be fresh and hold a bar too.

        It judges no age. Data fills `status` under the written lag, and this
        only reads it. An empty snapshot, or a caller that names nothing it needs,
        halts, because an empty input counts as a missing one (hard limit 3).
        """
        if not isinstance(needed, Mapping) or any(
            isinstance(v, str) or not isinstance(v, Collection) for v in needed.values()
        ):
            raise TypeError("require_fresh takes a mapping of instruments to the intervals needed")
        if not needed or not all(needed.values()):
            raise Halt("the caller names no bar it needs from the snapshot")
        if not self.status and not self.bars:
            raise Halt(f"the snapshot for {self.decision_at.isoformat()} is empty")
        for instrument in sorted(set(needed) | set(self.status) | set(self.bars)):
            status = self.status.get(instrument)
            if status is None and instrument not in self.bars:
                raise Halt(f"{instrument} missing for the session")
            if status is None:
                raise Halt(f"{instrument} has a bar and no status")
            if status != BarStatus.FRESH:
                raise Halt(f"{instrument} {status} for the session")
            by_interval = self.bars.get(instrument, {})
            if not any(by_interval.values()):
                raise Halt(f"{instrument} is fresh and has no bar")
            for interval in sorted(needed.get(instrument, ())):
                if not by_interval.get(interval):
                    raise Halt(f"{instrument} has no {interval} bar for the session")


@dataclass(frozen=True)
class SealedLeg(_Record):
    """What marketlake's sealed day answered for one instrument a provisional snapshot read.

    Every row is in the form of `Quote.received`, as marketlake's reader gave it.

    - `ticker` is the security master's for the day, and `None` where it gives none.
    - `partition` is the sealed partition's vintage id, and `None` where none was read.
    - `used` holds every row captured at the instant of the quote's `captured_at`, in
      the minute of the quote's own `snap_ts`. It is `None` where the snapshot used no
      quote of the instrument or nothing could be read, and empty where that minute
      was read and holds no such row.
    - `absent` is what marketlake's `SnapAbsent` said, where it said the minute holds
      no data row, and otherwise `None`.
    - `newest` holds the rows at the instrument's newest capture instant by the cut,
      15 seconds before the decision.
    - `late` holds the rows captured after that cut and by the decision.
    - `reason` is why nothing could be read for the instrument, and otherwise `None`.
    """

    ticker: str | None
    partition: str | None
    used: tuple[Mapping[str, str | None], ...] | None
    absent: str | None
    newest: tuple[Mapping[str, str | None], ...]
    late: tuple[Mapping[str, str | None], ...]
    reason: str | None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.absent is not None and self.used != ():
            raise ValueError("a minute marketlake says is absent holds no used row")
        if self.reason is not None and (self.used is not None or self.newest or self.late):
            raise ValueError("an instrument nothing could be read of holds no row")


@dataclass(frozen=True)
class SealedRows(_Record):
    """The sealed rows of each instrument one provisional snapshot read, as marketlake answered.

    `data.sealed_rows` reads them after the seal, and #11's comparison reads them
    beside the snapshot.

    - `decision_at` is the snapshot's decision, and `day` its session.
    - `quarantine` is the SHA-256 of the `quarantine.jsonl` the read relied on, and
      `legs` holds each instrument's answer.
    - `never` names each partition the manifest never listed by the end of the
      window the command reads, and no instrument of that day is read. `why`
      then says why, in the words of that last read, and `manifest` is the
      SHA-256 of the manifest it read. Such a record holds no leg, and every
      other record holds no `never`, no `why` and no `manifest`.

    `same_answer` says when two records hold the same answer of marketlake's.
    """

    decision_at: datetime
    day: date
    quarantine: str | None
    legs: Mapping[InstrumentId, SealedLeg]
    never: tuple[str, ...]
    why: tuple[str, ...]
    manifest: str | None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.never and self.legs:
            raise ValueError("a record of partitions that never arrived holds no leg")
        if not self.never and (self.manifest is not None or self.why):
            raise ValueError("a manifest and a reason go only with partitions that never arrived")
        if self.never and (self.manifest is None or not self.why):
            raise ValueError("partitions that never arrived are named with a manifest and a reason")

    def same_answer(self, other: SealedRows) -> bool:
        """Whether `other` holds the same answer: every field but the manifest and the reasons.

        The manifest changes with each upload of marketlake's, and the reasons
        name what the last read met, so neither counts, and neither does
        anything a header holds, such as the release.
        """
        names = ("decision_at", "day", "quarantine", "legs", "never")
        return all(getattr(self, name) == getattr(other, name) for name in names)


@dataclass(frozen=True)
class Basket(_Record):
    """Instruments in a fixed ratio, such as `{USO: 1, GLD: -h}` for a spread.

    A leg is a number of shares per unit of the basket, never an amount of
    dollars. A model that weighs its legs in dollars divides each weight by the
    price it decided on before it writes the leg. A basket names at least one
    leg.
    """

    legs: Mapping[InstrumentId, Statistic]

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.legs:
            raise ValueError("a basket names at least one leg")


@dataclass(frozen=True)
class Forecast(_Record):
    """What one strategy expects of one basket.

    `direction` is 1 to hold the basket long, -1 to hold it short and 0 to hold
    none of it. A flat forecast names its legs too, so a target built from it
    writes each one as zero rather than leaving it out. `confidence` is between
    0 and 1.
    """

    strategy: str
    basket: Basket
    direction: int
    horizon_sessions: int
    confidence: Statistic

    def __post_init__(self) -> None:
        super().__post_init__()
        if type(self.direction) is not int or self.direction not in (-1, 0, 1):
            raise ValueError(f"direction {self.direction!r} is not -1, 0 or 1")
        if type(self.horizon_sessions) is not int or self.horizon_sessions < 1:
            raise ValueError(f"horizon {self.horizon_sessions!r} is not one session or more")
        if not self.confidence.is_finite() or not 0 <= self.confidence <= 1:
            raise ValueError(f"confidence {self.confidence} is not between 0 and 1")


@dataclass(frozen=True)
class Signal(_Record):
    """One value an alpha model computed for a decision, and the sessions it read.

    `first_session` and `last_session` are the first and the last session whose
    prices the value read.
    """

    name: str
    value: Statistic
    first_session: date
    last_session: date


@dataclass(frozen=True)
class ForecastSet(_Record):
    """What an alpha model returns: its forecasts and the signals behind them.

    It holds at least one forecast and one signal, because an output file with
    no entries halts its reader, and a missing forecast never reads as flat.
    """

    forecasts: tuple[Forecast, ...]
    signals: tuple[Signal, ...]

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.forecasts:
            raise ValueError("a forecast set holds at least one forecast")
        if not self.signals:
            raise ValueError("a forecast set holds at least one signal")
        names = [signal.name for signal in self.signals]
        if repeated := sorted({n for n in names if names.count(n) > 1}):
            raise ValueError(f"a forecast set holds more than one signal named {repeated[0]}")


@dataclass(frozen=True)
class Constraints(_Record):
    """One strategy's limits for one decision, as the risk model writes them.

    `max_order_qty` and `max_position` hold one share count per instrument,
    because the legs of a spread differ in shares. `core.tighten` checks every
    field before anything reads one.
    """

    strategy: str
    max_order_qty: Mapping[InstrumentId, Quantity]
    max_position: Mapping[InstrumentId, Quantity]
    max_gross: Money
    max_open_orders: int
    max_net: Money
    loss_stop: Money
    moc_cutoff: int


@dataclass(frozen=True)
class HardCaps(_Record):
    """What only the owner writes, by hand, as `core.parse_caps` reads it.

    Every field but the last is a limit of the risk gate or a part of one. The
    last, `share_step`, is the broker account's rule rather than a limit: the
    step a share count moves in, which portfolio construction rounds a target
    to. The net cap is computed from `share`, V and `stress_move` rather than
    written. `stress_low` and `stress_high` are the sane range of the stress
    move, both ends allowed, `stress_vintage` the SHA-256 of the vintage it was
    measured over, `stress_through` that vintage's last session and
    `stress_max_age_days` the days after it that a decision may still use it.
    """

    max_order_qty: Mapping[InstrumentId, Quantity]
    max_position: Mapping[InstrumentId, Quantity]
    max_gross: Money
    max_open_orders: int
    loss_stop: Money
    moc_cutoff: int
    share: Statistic
    stress_move: Statistic
    stress_low: Statistic
    stress_high: Statistic
    stress_vintage: str
    stress_through: date
    stress_max_age_days: int
    share_step: Quantity


@dataclass(frozen=True)
class TargetPortfolio(_Record):
    decision_at: datetime
    strategy: str
    shares: Mapping[InstrumentId, Quantity]


@dataclass(frozen=True)
class Sizing(_Record):
    """How one strategy's target was sized.

    - `wanted` is each leg's shares before any limit, to the nearest at the
      places a quantity declares, with half a place going toward zero.
    - `cut` names each limit that alone would make the target smaller before
      its rounding, in the order the gate reads them.
    """

    strategy: str
    wanted: Mapping[InstrumentId, Quantity]
    cut: tuple[Limit, ...]

    def __post_init__(self) -> None:
        super().__post_init__()
        if list(self.cut) != [limit for limit in _PASSABLE if limit in self.cut]:
            raise ValueError(
                f"cut names {', '.join(self.cut)}, which is out of order, twice, or not "
                "max_position, max_gross or max_net"
            )


class OrderType(StrEnum):
    MARKET = "market"
    MARKET_ON_CLOSE = "market_on_close"


class TimeInForce(StrEnum):
    """How long an order stands: the day, or the closing auction alone."""

    DAY = "day"
    CLS = "cls"


@dataclass(frozen=True)
class OrderIntent(_Record):
    """One order the platform means to send. `qty` is signed, negative for a sale.

    The pairs of `type` and `time_in_force` are a market order for the day and
    a market-on-close order at `cls`, and the gate halts on any other.
    """

    client_order_id: str
    strategy: str
    instrument: InstrumentId
    qty: Quantity
    type: OrderType
    time_in_force: TimeInForce


@dataclass(frozen=True)
class Correction(_Record):
    """One journal entry that moved cash or a position by anything but a fill or a listed record.

    `seq` is the entry's number, `at` the journal's stamp on it, `built_at`,
    and `repositions` whether it moved a position. A broker's correction or
    bust of a fill is such an entry. A fill of the platform's own order and a
    broker record on the closed list are not.
    """

    seq: int
    at: datetime
    repositions: bool


@dataclass(frozen=True)
class Book(_Record):
    """The positions, open orders and cash the journal's replay gives, and what qualifies them.

    - `open_orders_by_strategy` holds each order the gate approved that has
      not ended, at its unfilled remainder.
    - `in_doubt` names each instrument with a `sending` entry that no later
      entry settles. That order is open too, and every range and the count of
      open orders include it there.
    - `corrections` holds one `Correction` per entry that is one, in the
      journal's order.
    """

    positions_by_strategy: Mapping[str, Mapping[InstrumentId, Quantity]]
    open_orders_by_strategy: Mapping[str, tuple[OrderIntent, ...]]
    cash: Money
    replayed_through: int
    in_doubt: tuple[InstrumentId, ...]
    corrections: tuple[Correction, ...]


class OrderState(StrEnum):
    """Where an order stands. The table of moves between them is `journal/orders.py`'s."""

    INTENDED = "Intended"
    APPROVED = "Approved"
    REFUSED = "Refused"
    ABANDONED = "Abandoned"
    SENDING = "Sending"
    IN_DOUBT = "InDoubt"
    ACKNOWLEDGED = "Acknowledged"
    PARTLY_FILLED = "PartlyFilled"
    FILLED = "Filled"
    REJECTED = "Rejected"
    EXPIRED = "Expired"
    LOST = "Lost"
    CANCEL_SENT = "CancelSent"
    CANCELLED = "Cancelled"


@dataclass(frozen=True)
class OrderEntry(_Record):
    """One journal entry that moved an order, by its number and the name of its kind."""

    seq: int
    kind: str


@dataclass(frozen=True)
class OrderRecord(_Record):
    """One order as the journal's entries leave it.

    - `decision` is the number of the `decision` entry that planned it.
    - `broker_order_id` is the broker's id, or `None` before an `ack`.
    - `filled` is the total of its fills, signed as the order's quantity is.
    - `entries` names each entry that moved it, oldest first. A `disputed_fill`
      and a repeated `fill` move no order, so neither is named.
    - `sent_at` is its `sending` entry's `built_at`, or `None` before one.
    - `cancel_at` is the `built_at` of its first `cancel` entry since it last
      left `CancelSent`, or `None` before one, which the unsettled cancel's
      deadline counts from. A cancel the broker refused lends a later cancel
      none of its age.
    - `acked_at` is its `ack` entry's `built_at`, or `None` before one, which
      the outcome match counts a day order's window from. A refused cancel's
      return to `Acknowledged` leaves it as it was.
    """

    intent: OrderIntent
    decision: int
    state: OrderState
    broker_order_id: str | None
    filled: Quantity
    entries: tuple[OrderEntry, ...]
    sent_at: datetime | None
    cancel_at: datetime | None
    acked_at: datetime | None


class FillBasis(StrEnum):
    """What price a simulated fill was given. A broker's own fill carries none."""

    SIGNAL_CLOSE = "signal_close"
    OFFICIAL_CLOSE = "official_close"
    QUOTE = "quote"


@dataclass(frozen=True)
class Fill(_Record):
    """One fill as the broker reported it. `qty` is signed, negative for a sale.

    - `at_text` is the time as the broker wrote it, beside `at` in UTC.
    - `excess_places` names each field whose received value carries more places
      than declared, which is kept rather than rounded.
    - `basis` is `None` on a broker's fill, so a simulated one can never be
      read as real or calibrate the cost model.
    """

    fill_id: str
    correction_id: str | None
    broker_order_id: str
    client_order_id: str | None
    instrument: InstrumentId
    qty: Quantity
    price: Price
    at_text: str
    at: datetime
    received_at: datetime
    excess_places: tuple[str, ...]
    basis: FillBasis | None


class RecordKind(StrEnum):
    """What a record the broker booked on its own is, in the platform's words.

    An adapter maps the broker's own type to one of these, and a type it does
    not map to `other`. Only a fee, debit interest and a dividend can explain
    a cash difference, as `execution/records.toml` lists them with a range.
    """

    FEE = "fee"
    INTEREST = "interest"
    DIVIDEND = "dividend"
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"
    OTHER = "other"


@dataclass(frozen=True)
class BrokerRecord(_Record):
    """One record the broker booked on its own, as its activities read lists it.

    - `record_id` is the broker's own id for the record.
    - `amount` is the cash it moved, a credit above zero and a debit below.
    - `instrument` is the one it concerns, such as a dividend's, or `None`.
    - `at` is when the broker dated it, in UTC.
    - `excess_places` names each field whose received value carries more places
      than declared, which is kept rather than rounded.
    """

    record_id: str
    kind: RecordKind
    amount: Money
    instrument: InstrumentId | None
    at: datetime
    received_at: datetime
    excess_places: tuple[str, ...]


class Outcome(StrEnum):
    """What a broker's answer comes to, in one closed set.

    `not_sent` is for a proof that nothing left, such as a connection refused
    before any byte. `may_hold` is for a submit's answer that does not rule out
    that the broker holds the order, and gives no copy the adapter can read: a
    success or a refusal it cannot read, and a refusal of a repeated id.
    `unknown` is for every other answer an adapter cannot classify. Only a
    lookup answers `not_found`, and only a search for an order answers `several`.
    """

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    NOT_SENT = "not_sent"
    MAY_HOLD = "may_hold"
    UNKNOWN = "unknown"
    NOT_FOUND = "not_found"
    SEVERAL = "several"


class BrokerState(StrEnum):
    """Where a broker says an order stands, in the platform's words."""

    WORKING = "working"
    PENDING_CANCEL = "pending_cancel"
    FILLED = "filled"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class BrokerOrder(_Record):
    """One order as the broker holds it, in the platform's types.

    `qty` and `filled` are signed, negative for a sale. `type` and
    `time_in_force` are `None` where the broker names one the platform does
    not send.
    """

    broker_order_id: str
    client_order_id: str | None
    instrument: InstrumentId
    qty: Quantity
    filled: Quantity
    type: OrderType | None
    time_in_force: TimeInForce | None
    state: BrokerState
    submitted_at: datetime


def _received_at(at: object) -> None:
    if not isinstance(at, datetime) or at.utcoffset() != timedelta(0):
        raise ValueError("an answer's time of receipt is not a UTC time")


@dataclass(frozen=True)
class Ack(_Record):
    """A broker's answer about one order, with the bytes it sent beside the converted value.

    `raw` is a body and never a header. An `accepted` with no broker's order
    id, and a time that is not UTC, raise. A submit's answer is
    taken only where it is exactly an `Ack`, its id none or exactly a `str`,
    `raw` exactly `bytes` and `received_at` exactly a `datetime`. Any other is
    in doubt.
    """

    outcome: Outcome
    broker_order_id: str | None
    order: BrokerOrder | None
    raw: bytes = dataclasses.field(repr=False)
    received_at: datetime

    def __post_init__(self) -> None:
        super().__post_init__()
        _received_at(self.received_at)
        if self.outcome == Outcome.ACCEPTED and not self.broker_order_id:
            raise ValueError("an accepted order carries no broker's order id")


@dataclass(frozen=True)
class FoundOrder(_Record):
    answer: Outcome
    rows: tuple[BrokerOrder, ...]
    whole_list: bool
    raw: bytes = dataclasses.field(repr=False)


@dataclass(frozen=True)
class OrderLookup(_Record):
    """One answer a broker gave about one order, stored as it came before anything judges it.

    `found` is the answer to a read of the order list that maps an order in
    doubt, from `since`, and `answer` the answer to a lookup by the broker's id.
    Exactly one of the two is set. `asked_at` is the platform's clock just
    before the call, which bounds when the broker read its list.
    """

    client_order_id: str
    since: datetime | None
    asked_at: datetime
    found: FoundOrder | None
    answer: Ack | None

    def __post_init__(self) -> None:
        super().__post_init__()
        _received_at(self.asked_at)
        if (self.found is None) == (self.answer is None):
            raise ValueError("a stored lookup holds a list's answer or a lookup's, and not both")


# The most bytes a broker read holds in all its pages. Alpaca's order list gives at most 500
# orders a page, and an order is about a kilobyte, so this is several thousand orders.
READ_LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True)
class ReceivedPage(_Record):
    """One page of a broker read as it came: its body, never a header, and when it came."""

    body: bytes = dataclasses.field(repr=False)
    at: datetime

    def __post_init__(self) -> None:
        super().__post_init__()
        _received_at(self.at)


class _BrokerRead(_Record):
    """What every broker read checks of its pages.

    - A read holds at least one page, because an empty answer is one the
      broker gave, and a read that failed raises instead.
    - One whose pages are past `READ_LIMIT` is not `whole`.
    """

    received: tuple[ReceivedPage, ...]
    whole: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.received:
            raise ValueError("a broker read holds no page the broker sent")
        size = sum(len(page.body) for page in self.received)
        if self.whole and size > READ_LIMIT:
            raise ValueError(f"a read of {size} bytes, past {READ_LIMIT}, is not whole")


@dataclass(frozen=True)
class PositionsRead(_BrokerRead):
    """The positions the broker holds. `whole` says that every page came."""

    positions: Mapping[InstrumentId, Quantity]
    received: tuple[ReceivedPage, ...]
    whole: bool


@dataclass(frozen=True)
class OrdersRead(_BrokerRead):
    """The broker's orders, the open ones or every one since a time."""

    orders: tuple[BrokerOrder, ...]
    received: tuple[ReceivedPage, ...]
    whole: bool


@dataclass(frozen=True)
class FillsRead(_BrokerRead):
    fills: tuple[Fill, ...]
    received: tuple[ReceivedPage, ...]
    whole: bool


@dataclass(frozen=True)
class CashRead(_BrokerRead):
    """The account's cash, which `Broker.account` gives."""

    cash: Money
    received: tuple[ReceivedPage, ...]
    whole: bool


@dataclass(frozen=True)
class AccountSettings(_BrokerRead):
    """What bears on moving value out of the account, which `Broker.settings` gives.

    #659's account check judges it against the pins of the hard caps blob, at
    each recover and at the read after the close.

    - `crypto` is the account's crypto status as the broker words it, read from
      the account page the cash came from, or `None` where that page holds none.
    - `configuration` maps each setting of the account's configuration to its
      value as canonical JSON text, or is `None` where the broker answered none.
    - `whitelist` holds each whitelisted withdrawal address by its entry's id,
      never the address, with an empty id for an entry whose id cannot be read.
      It is `None` where the broker's answer was not a list, and where paper's
      caps leave the whitelist unread, which `whitelist_unread` tells apart.

    `received` holds the configuration's page and then the whitelist's, as they
    came, and the configuration's alone where the whitelist was not read. A
    broker that holds no configuration, as the simulated one, answers `None`,
    an empty whitelist and no crypto status, on one page of its own.
    """

    crypto: str | None
    configuration: Mapping[str, str] | None
    whitelist: tuple[str, ...] | None
    received: tuple[ReceivedPage, ...]
    whole: bool

    @property
    def whitelist_unread(self) -> bool:
        """Whether nobody asked for the whitelist, so no page of it came."""
        return self.whitelist is None and len(self.received) == 1


@dataclass(frozen=True)
class RecordsRead(_BrokerRead):
    """The records the broker booked on its own since a time, which `Broker.activities` gives."""

    records: tuple[BrokerRecord, ...]
    received: tuple[ReceivedPage, ...]
    whole: bool


@dataclass(frozen=True)
class ClockRead(_BrokerRead):
    """The broker's time, with when the platform asked for it and how long the answer took.

    `asked_at` is the platform's UTC time just before the request, and
    `round_trip_us` the microseconds from the request to the answer on the
    monotonic clock, which a step of the wall clock does not move. `offset_us`
    is the broker's time less the middle of that round trip, positive where the
    broker's clock is ahead. The adapter measures all three, so a replay judges
    a stored read by its own fields alone, as the run did. `ClockRead.measured`
    works the offset out, and a read whose offset is not the one its other
    fields give raises.
    """

    at: datetime
    asked_at: datetime
    round_trip_us: int
    offset_us: int
    received: tuple[ReceivedPage, ...]
    whole: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        _received_at(self.at)
        _received_at(self.asked_at)
        for name in ("round_trip_us", "offset_us"):
            if type(getattr(self, name)) is not int:
                raise ValueError(f"a read of the broker's clock holds a {name} that is no integer")
        if self.round_trip_us < 0:
            raise ValueError("a read of the broker's clock took less than no time")
        if self.offset_us != _offset_us(self.at, self.asked_at, self.round_trip_us):
            raise ValueError("a read of the broker's clock holds an offset its times do not give")

    @classmethod
    def measured(
        cls,
        at: datetime,
        asked_at: datetime,
        round_trip_us: int,
        received: tuple[ReceivedPage, ...],
        whole: bool = True,
    ) -> ClockRead:
        """The read of the broker's time `at`, asked at `asked_at`, with its offset worked out."""
        offset = _offset_us(at, asked_at, round_trip_us)
        return cls(at, asked_at, round_trip_us, offset, received, whole)


def _offset_us(at: datetime, asked_at: datetime, round_trip_us: int) -> int:
    """The broker's time less the middle of the round trip, in whole microseconds."""
    return (at - asked_at) // timedelta(microseconds=1) - round_trip_us // 2


@dataclass(frozen=True)
class AccountRead(_Record):
    """The broker's five reads of one account, in the order they were made.

    The records follow the cash and the fills come last, so a record or a fill
    that lands between two reads shows as a difference and never as a match.
    `since` is the time the records and the fills were asked from.
    """

    positions: PositionsRead
    open_orders: OrdersRead
    cash: CashRead
    since: datetime
    records: RecordsRead
    fills: FillsRead

    @property
    def reads(
        self,
    ) -> Mapping[str, PositionsRead | OrdersRead | CashRead | RecordsRead | FillsRead]:
        """Each read by the name of its broker call, in order."""
        return {
            "positions": self.positions,
            "open_orders": self.open_orders,
            "account": self.cash,
            "activities": self.records,
            "fills": self.fills,
        }

    @property
    def short(self) -> tuple[str, ...]:
        """The name of each read that did not come whole, which a caller halts on."""
        return tuple(name for name, part in self.reads.items() if not part.whole)


@dataclass(frozen=True)
class AfterClose(_Record):
    """What execution's read after the close found of the orders of one session's decisions.

    - `session` is the session whose close the read came after.
    - `read` is the number of the `read` entry that names the read's capture.
    - `settled` names each order of the session's decisions that had ended by
      the read, and `open` each that had not, by client order id, in the order
      they were planned. An order of a `close` is of the decision that planned
      it. On shadow a market-on-close order is open here, since
      the simulator fills it only once a decision's prices hold the close.
    """

    session: date
    read: int
    settled: tuple[str, ...]
    open: tuple[str, ...]


@dataclass(frozen=True)
class JournalAck(_Record):
    seq: int
    entry_hash: str


class Limit(StrEnum):
    """What a refusal names: one of the seven limits, or one of five states that refuse.

    The seven come in the order the gate reads them.
    """

    MAX_ORDER_QTY = "max_order_qty"
    MAX_POSITION = "max_position"
    MAX_GROSS = "max_gross"
    MAX_OPEN_ORDERS = "max_open_orders"
    MAX_NET = "max_net"
    LOSS_STOP = "loss_stop"
    MOC_CUTOFF = "moc_cutoff"
    STOP = "stop"
    CLOSE_ENTRY = "close_entry"
    IN_DOUBT = "in_doubt"
    POSITION = "position"
    SPLIT = "split"


# The five states carry no figure, because nothing was measured against a bound.
_STATES = frozenset({Limit.STOP, Limit.CLOSE_ENTRY, Limit.IN_DOUBT, Limit.POSITION, Limit.SPLIT})
# The three limits an order that only reduces may go out past, in the order the gate reads
# them. They are the three a target is sized within, too.
_PASSABLE = (Limit.MAX_POSITION, Limit.MAX_GROSS, Limit.MAX_NET)


@dataclass(frozen=True)
class PastLimit(_Record):
    """One of `max_position`, `max_gross` and `max_net` that is past with an order counted.

    `value` is the size of the figure at the end of its range further from
    zero. The gate compares the exact figure, and this one is rounded for the
    record, so it can equal `bound`.
    """

    limit: Limit
    value: Quantity
    bound: Quantity

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.limit not in _PASSABLE:
            raise ValueError(f"{self.limit!r} is not max_position, max_gross or max_net")
        if not self.value.is_finite() or not self.bound.is_finite() or self.value < self.bound:
            raise ValueError(f"{self.limit} at {self.value} is not past {self.bound}")


@dataclass(frozen=True)
class LossReading(_Record):
    """The day's loss against its stop, and the session V was valued at.

    The gate compares the exact figures, and `loss` and `bound` are rounded for
    the record, so a loss past its bound can read as equal to it.
    """

    loss: Money
    bound: Money
    past: bool
    session: date

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.loss.is_finite() or not self.bound.is_finite():
            raise ValueError(f"a loss of {self.loss} against a stop of {self.bound} is not finite")
        if not (self.loss >= self.bound if self.past else self.loss <= self.bound):
            raise ValueError(
                f"a loss of {self.loss} against a stop of {self.bound} does not read "
                f"past as {self.past}"
            )


@dataclass(frozen=True)
class Verdict(_Record):
    """What the gate answered for one order, and what it read to answer.

    - `limit` names what refused the order, with the figure and its `bound`
      where one of the seven limits did.
    - `missing_term` is `position` for an order that names no strategy, whose
      position nothing can be measured against.
    - `adding` is false only for an order `core.classify` says reduces.
    - `worst_loss` is the strategy's loss under the stress move with the order
      counted, or `None` where the order names no strategy.
    - `stress_move` is the stress move the check used, which a stress record can
      hold above the hard caps' own.
    - `loss` is the day's loss the check read.
    - `past` names each of the three limits an order that only reduces may go
      out past, where the figure with this order counted is over its bound.

    A verdict that contradicts itself raises, which `decode` gives as a
    `CodecError`.
    """

    approved: bool
    limit: Limit | None
    value: Quantity | None
    bound: Quantity | None
    missing_term: str | None
    adding: bool
    worst_loss: Money | None
    stress_move: Statistic
    loss: LossReading
    past: tuple[PastLimit, ...]

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.limit is not None and not isinstance(self.limit, Limit):
            raise ValueError(f"limit {self.limit!r} is not a limit")
        if self.approved and self.limit is not None:
            raise ValueError(f"an approval names {self.limit}")
        if not self.approved and self.limit is None:
            raise ValueError("a refusal names no limit")
        measured = self.limit is not None and self.limit not in _STATES
        if (self.value is not None, self.bound is not None) != (measured, measured):
            raise ValueError(
                f"a verdict on {self.limit} carries a value of {self.value} and a bound of "
                f"{self.bound}"
            )
        if self.missing_term != ("position" if self.limit == Limit.POSITION else None):
            raise ValueError(f"a verdict on {self.limit} lacks {self.missing_term!r}")
        named = [entry.limit for entry in self.past]
        if named != [limit for limit in _PASSABLE if limit in named]:
            raise ValueError(f"past names {', '.join(named)}, out of order or twice")
        if self.limit in _PASSABLE and self.limit not in named:
            raise ValueError(f"a refusal on {self.limit} leaves it out of past")
        if self.approved and self.adding and named:
            raise ValueError(f"an approval that adds is past {', '.join(named)}")
        if self.limit == Limit.LOSS_STOP and not self.loss.past:
            raise ValueError("a refusal on loss_stop reads a loss inside the stop")
        if not self.stress_move.is_finite() or self.stress_move <= 0:
            raise ValueError(f"a verdict carries a stress move of {self.stress_move}")
        if self.approved and (self.worst_loss is None or not self.worst_loss.is_finite()):
            raise ValueError(f"an approval carries a worst loss of {self.worst_loss}")
        if self.approved and self.adding and self.worst_loss <= 0:
            raise ValueError(f"an approval that adds carries a worst loss of {self.worst_loss}")


class CostKind(StrEnum):
    """What a cost term estimates.

    A `charge` is a commission or a fee the broker books. A `gap` is the gap
    from the quote's midpoint at the decision to the fill. The two stay apart,
    as docs/design.md's commission line asks, so a broker that charges no
    commission never reads as costing nothing.
    """

    CHARGE = "charge"
    GAP = "gap"


class CostSide(StrEnum):
    """The side of a trade a cost term applies to: either one, or a sale alone."""

    BOTH = "both"
    SELL = "sell"


@dataclass(frozen=True)
class CostTerm(_Record):
    """One figure of an instrument's cost, and where it came from.

    `fixed` is charged once per trade, `per_share` on each share, and
    `per_dollar` on each dollar traded. `source` is a dated published text,
    `Assumed` and how the figure was worked out, or `placeholder:` and the reason
    there is neither.
    """

    kind: CostKind
    side: CostSide
    fixed: Money
    per_share: Rate
    per_dollar: Rate
    source: str


@dataclass(frozen=True)
class CostSchedule(_Record):
    """Each instrument's cost terms, written once per strategy and decision."""

    terms: Mapping[InstrumentId, tuple[CostTerm, ...]]

    def estimate(
        self,
        instrument: InstrumentId,
        qty: Decimal,
        price: Decimal,
        kind: CostKind | None = None,
    ) -> Decimal:
        """What trading `qty` shares at `price` would cost, rounded to no field's places.

        `qty` is negative for a sale, and `price` is the one the caller sizes
        the trade at. `kind` picks the charge or the gap alone, and `None` asks
        for both and adds them. Zero shares cost zero, at any price and with any terms, so a leg
        that does not trade needs none.

        A trade in an instrument with no term of a kind asked for halts,
        because an absent term never reads as a cost of zero (hard limit 3).
        So does a quantity that is not finite, and a price that is not above
        zero, since a price of zero would charge nothing per dollar.
        """
        if not qty.is_finite():
            raise Halt(f"{instrument} has a trade of {qty} shares, which has no cost")
        if qty == 0:
            return Decimal(0)
        asked = tuple(CostKind) if kind is None else (kind,)
        terms = [t for t in self.terms.get(instrument, ()) if t.kind in asked]
        if absent := [k for k in asked if k not in {t.kind for t in terms}]:
            raise Halt(f"{instrument} has no {' and no '.join(absent)} term in the schedule")
        if not price.is_finite() or price <= 0:
            raise Halt(f"{instrument} has a trade priced at {price}, which has no cost")
        shares = abs(qty)
        return sum(
            (
                t.fixed + t.per_share * shares + t.per_dollar * shares * price
                for t in terms
                if t.side == CostSide.BOTH or qty < 0
            ),
            Decimal(0),
        )


@dataclass(frozen=True)
class Valuation(_Record):
    """V, the account's value at one session's official closes, and its parts.

    `value` is `cash` plus each position at its mark, rounded to the places
    `Money` declares, and a valuation that says otherwise raises.
    """

    session: date
    value: Money
    cash: Money
    positions: Mapping[InstrumentId, Quantity]
    marks: Mapping[InstrumentId, Price]
    replayed_through: int

    def __post_init__(self) -> None:
        super().__post_init__()
        if unmarked := sorted(set(self.positions) - set(self.marks)):
            raise ValueError(f"a valuation holds {unmarked[0]} with no mark")
        try:
            whole = worth("the valuation's value", self.cash, self.positions, self.marks)
            # A change of `Money`'s places would refuse the valuations already
            # stored, and a release rolled back would refuse the new ones. So a
            # release that reads both ships before one that writes the new.
            parts = rounded("the valuation's value", whole, _MONEY_PLACES)
        except Halt as error:
            raise ValueError(error.reason) from error
        if self.value != parts:
            raise ValueError(
                f"a valuation of {self.value} is not its cash and positions, which come to {parts}"
            )


class StopState(StrEnum):
    """What the order path found of the loss stop: no firing, one that stands, or no answer."""

    ABSENT = "absent"
    FIRED = "fired"
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class PlannedClose(_Record):
    """What the gate reads of the journal's `close` entry that plans the order it checks.

    `strategy` is the one strategy the entry closes after a trade of the
    broker's own, and `orders` one order for each leg still open. The gate
    imports no journal, so the order path builds this from the entry the
    journal holds, and no caller hands one in.
    """

    strategy: str
    orders: tuple[OrderIntent, ...]


@dataclass(frozen=True)
class GateInputs(_Record):
    """What the order path reads for one check, beside the book, the snapshot and the limits.

    `caps` are the hard caps as they read as the order's send began, `valuation`
    the session's V or `None` where none was found, and `close_entry` the close
    after a broker's trade that plans the order, or `None` for an order any
    other entry plans. `stress_of` names the
    strategy whose stress records hold the caps for an order whose limits are no
    strategy's own, a contract suite's, and is `None` for every other order.
    `loss_book` is the book the day's loss is measured on, the strategies' alone
    where the checked book holds a contract suite's orders and cash too, since V
    is the strategies' alone. `None` measures it on the checked book.
    """

    caps: HardCaps
    valuation: Valuation | None
    stop: StopState
    close_entry: PlannedClose | None
    stress_of: str | None
    loss_book: Book | None


class StrategyEnd(StrEnum):
    """How a strategy's part of one decision's plan ended in the send stage."""

    SENT = "sent"
    NO_ORDER_NEEDED = "no order needed"
    PARTLY_SENT = "partly sent"
    OFF = "off"


@dataclass(frozen=True)
class SentOrder(_Record):
    """One planned order and the state the journal shows it in once the stage ended."""

    client_order_id: str
    state: OrderState


@dataclass(frozen=True)
class StrategySent(_Record):
    """How one strategy's orders ended, and why where they ended short of being sent."""

    strategy: str
    end: StrategyEnd
    reason: str


@dataclass(frozen=True)
class Remainder(_Record):
    """What a target leaves undone because it is no multiple of the account's share step.

    `qty` is the trade no order makes: the target less what is held and open,
    less the planned order. So a long fraction left held reads as a sale not
    made, below zero.
    """

    strategy: str
    instrument: InstrumentId
    qty: Quantity


@dataclass(frozen=True)
class SendOutcome(_Record):
    """What execution's send stage did with one decision's plan.

    `orders` holds each planned order's id and end state, in the plan's
    order, after each order of a close the decision sent. `strategies` holds
    one line per strategy of the deployment, sorted by name. `remainders` names
    each position a target leaves a part of that no order of this account's
    share step can trade.
    """

    decision_at: datetime
    orders: tuple[SentOrder, ...]
    strategies: tuple[StrategySent, ...]
    remainders: tuple[Remainder, ...]


@dataclass(frozen=True)
class BucketObject(_Record):
    """An object read from a bucket the platform may only read, such as marketlake's.

    `version` is the bucket's version of the object, and `sha256` the
    whole-object SHA-256 the bucket stored with it. Either is `None` where the
    bucket holds none, which the reader refuses.
    """

    key: str
    data: bytes
    version: str | None
    sha256: str | None


@dataclass(frozen=True)
class BlobRef(_Record):
    key: str
    sha256: str


@dataclass(frozen=True)
class StoredBlob(_Record):
    ref: BlobRef
    etag: str
    stored_at: datetime


@dataclass(frozen=True)
class BlobHeader(_Record):
    """The header every output file and decision result begins with.

    `inputs` maps each input's key to its SHA-256. `config_hashes` maps each
    strategy the blob concerns to the SHA-256 of that strategy's tracked
    configuration file. A stage that belongs to one strategy records that
    strategy alone, and a stage the deployment's strategies share records
    every one of them, so a change to one strategy's file leaves every other
    strategy's blobs naming the same version. Where a file cannot be read, as
    the kill switch's blobs name it when no stage table builds, its SHA-256 is
    `core.strategy.NO_BYTES`, the hash of no bytes. The codec writes the map with
    its keys sorted, so its bytes do not depend on the order it was built in.
    """

    format: int
    deployment: str
    run: str
    stage: str
    kind: str
    decision_at: datetime
    inputs: Mapping[str, str]
    release: str
    config_hashes: Mapping[str, str]

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.config_hashes, Mapping) or not self.config_hashes:
            raise ValueError("a header names the configuration hash of at least one strategy")
        for strategy, digest in self.config_hashes.items():
            if not is_name(strategy):
                raise ValueError(f"strategy {strategy!r} cannot be part of a key")
            if not is_sha256(digest):
                raise ValueError(
                    f"strategy {strategy}'s configuration hash {digest!r} is not a lower case "
                    "hex SHA-256"
                )


@dataclass(frozen=True)
class RestartRecord(_Record):
    format: int
    worker: str
    restart_count: int
    exit_status: int | None
    signal: str | None
    error_tail: str


@dataclass(frozen=True)
class HaltRecord(_Record):
    """Why a decision halted, and what it leaves behind.

    `unstored` lists each capture the process still held that is not stored,
    for any reason, such as S3 not answering or its key holding other bytes, by
    the key it was trying and its SHA-256. design.md's `### Rule 1:
    a write S3 refuses or does not answer` refuses a `clear` of the halt until
    each is stored or journaled as lost. `ithildin halt clear` refuses while
    one is not stored at the key named here, and journaling one as lost is #11's.
    """

    reason: str
    cause: BlobRef | None
    restart_records: tuple[RestartRecord, ...]
    found_outputs: tuple[BlobRef, ...]
    unstored: tuple[BlobRef, ...]


@dataclass(frozen=True)
class DecisionResult(_Record):
    header: BlobHeader
    outputs: tuple[BlobRef, ...]
    halt: HaltRecord | None


@dataclass(frozen=True)
class SwitchPosition(_Record):
    """One container's restart switch as the supervisor last read it.

    `position` is `on`, `off`, `absent` where the store holds no switch, or
    `unread` where its value is neither `on` nor `off`.
    """

    component: str
    position: str


# The heartbeat's format once it carries the restart switches' positions.
HEARTBEAT_FORMAT = 2


@dataclass(frozen=True)
class Heartbeat(_Record):
    """A supervisor's beat, which monitoring reads to tell that a supervisor runs.

    From format 2 it carries each container's restart switch as the supervisor
    last read it, or `None` where it has read none or its last read failed.
    `read_heartbeat` reads a format 1 beat, which held no such field, with
    `restarts` as `None`.
    """

    format: int
    writer: str
    at: datetime
    restarts: tuple[SwitchPosition, ...] | None


@dataclass(frozen=True)
class _HeartbeatOne(_Record):
    """A format 1 beat, written before the beat carried the restart switches."""

    format: int
    writer: str
    at: datetime


def read_heartbeat(data: bytes) -> Heartbeat:
    """A stored beat of either format, or the codec's error where it is neither."""
    try:
        return decode(data, Heartbeat)
    except CodecError:
        old = decode(data, _HeartbeatOne)
        return Heartbeat(format=old.format, writer=old.writer, at=old.at, restarts=None)


@dataclass(frozen=True)
class Lease(_Record):
    """A lease's holder, down to the handler, and when it expires.

    The holder's fields are `None` while the lease is free. `status` is set
    only on a plan's lease, where it holds the run's status. `count` rises by one
    on every rewrite, so no two writes hold the same bytes and S3's tag, which can
    be a hash of them, never repeats. `owed` is set only on an account's lease,
    from a take of an expired lease at a tag the taker's process did not keep, or
    a person's clear, until the takeover is journaled, so a release in between leaves the takeover
    owed. `owed_from` and
    `owed_expired` name the holder the takeover is owed from and when its lease
    ran out, kept across that release and through a later taker that holds
    the lease with the takeover still owed, and are `None` for a person's clear.
    """

    format: int
    vm: str | None
    boot: str | None
    container: str | None
    restart_count: int | None
    handler: str | None
    release: str | None
    run: str | None
    taken: datetime | None
    expires: datetime | None
    status: str | None
    count: int
    owed: bool
    owed_from: str | None
    owed_expired: datetime | None


@dataclass(frozen=True)
class PlanDecision(_Record):
    """One decision of a plan: its UTC time and the strategies deciding at it."""

    at: datetime
    strategies: tuple[str, ...]


@dataclass(frozen=True)
class Plan(_Record):
    """A run's plan: its decisions, and the ping-only entries the dead-man check expects.

    A ping-only entry is a UTC time at which monitoring pings with no decision
    behind it, as `core/plan.py` says, and the run's stop waits for monitoring's
    record of each.

    `bundle` is the SHA-256 of the strategy bundle the run runs, and `None` here, because this
    is the plan of a run on the image's own strategies. A run on a bundle has a `BundlePlan`.
    """

    # On the class, so a plan of the image's strategies holds no such field in its bytes and a
    # release from before bundles still reads it.
    bundle: ClassVar[str | None] = None

    format: int
    deployment: str
    run: str
    mode: Mode
    release: str
    decisions: tuple[PlanDecision, ...]
    pings: tuple[datetime, ...]


@dataclass(frozen=True)
class BundlePlan(Plan):
    """The plan of a run on a strategy bundle, which it names by its SHA-256."""

    # By name alone, because `Plan` names `bundle` first, so it would come first by position too.
    bundle: str = field(kw_only=True)  # type: ignore[misc]


@dataclass(frozen=True)
class PingEntry(_Record):
    """Monitoring's record of one ping-only entry: whether it pinged, and why not where it did not.

    It is created once, after the ping is tried, so the supervisor's stop waits
    for it as it waits for each decision's results. `sent` means the ping is
    known to have gone. `failed` means it was tried and raised, such as on a
    timeout, so it may have reached the check, and `why` names the error.
    """

    format: int
    deployment: str
    run: str
    at: datetime
    writer: str
    sent: bool
    failed: bool
    why: str
    recorded_at: datetime


@dataclass(frozen=True)
class JournalEntry(_Record):
    """The one numbered record of what the platform did, chained to the entry before it.

    `body` holds a `kind` and that kind's fields, as plain JSON values: the
    codec refuses a decimal, a time or a record there, because it could not
    read one back as what it was.
    """

    seq: int
    format: int
    built_at: datetime
    body: Mapping[str, object]
    prev_hash: str

    def hash(self) -> str:
        """The SHA-256 of the entry's canonical bytes, which the next entry carries.

        This is the one place the entry's hash is computed. `decode` refuses
        bytes that are not the canonical encoding of what it parsed, so for an
        entry read back this equals the SHA-256 of the bytes S3 returned.
        """
        return hashlib.sha256(encode(self)).hexdigest()
