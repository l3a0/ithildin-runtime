"""What a journal entry holds: one frozen dataclass per kind, and the way to a body and back.

docs/architecture/08-crosscutting-concepts.md's `#### What a journal entry's
body holds, and how a retry is recognised` lists the kinds and who writes
each. In short:

- A body is the record's canonical JSON object with two more members, `kind`
  and `writer`, so each decimal, time and byte string has the codec's one form
  and `JournalEntry.body` stays plain JSON values.
- A kind's fields never change, and neither do those of a `core` type inside
  one, an enum's members or a check its constructor makes, because any of them
  can make every old entry undecodable. A changed shape is a new kind under a
  new name, and every kind ever written stays readable. tests/fixtures/orders
  holds one committed entry per kind.
- A body that names no kind this release knows, or whose fields are not that
  kind's, halts. A skipped entry would be a book built on part of the record.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import MappingProxyType

from ithildinruntime.core import (
    SUITE,
    UNNAMED,
    BlobRef,
    BrokerOrder,
    BrokerRecord,
    CodecError,
    Fill,
    Halt,
    JournalEntry,
    LossReading,
    Money,
    OrderIntent,
    Quantity,
    RecordKind,
    StopState,
    TargetPortfolio,
    Verdict,
    decode,
    encode,
    is_broker_id,
    is_end_cause,
    is_firing,
    is_halt_firing,
    is_name,
    is_registration_name,
    is_sha256,
    is_switch_name,
    shows_instrument,
)

__all__ = [
    "BREAKERS",
    "EXPLAINING",
    "KINDS",
    "PERSON_KINDS",
    "RAW_LIMIT",
    "UNKNOWN_ANSWER",
    "REASON_LIMIT",
    "ROW_OUTCOMES",
    "SOURCES",
    "SOURCE_BROKER",
    "AbandonedEntry",
    "AckEntry",
    "BreakerReleaseEntry",
    "CancelAnswerEntry",
    "CancelEntry",
    "CancelRefusedEntry",
    "CancelledEntry",
    "ClearEntry",
    "CloseEntry",
    "DecisionEntry",
    "DisputedFillEntry",
    "ExpiredEntry",
    "FillEntry",
    "GateAnswer",
    "HoldEntry",
    "InDoubtEntry",
    "IntentEntry",
    "LostEntry",
    "OpeningEntry",
    "PauseEntry",
    "OutsideFillEntry",
    "OutsideRecordEntry",
    "ReadEntry",
    "Record",
    "RejectedEntry",
    "RowCancelAnswerEntry",
    "RowCancelEntry",
    "SampleEndedEntry",
    "SampleOpenedEntry",
    "SendingEntry",
    "StopClearedEntry",
    "StopFiredEntry",
    "StopStoredEntry",
    "StrategyOffEntry",
    "StrategyOnEntry",
    "SuiteEndEntry",
    "SuiteEntry",
    "SwitchClearEntry",
    "SwitchClearNamedEntry",
    "SwitchDoneEntry",
    "SwitchPullEntry",
    "SwitchPullNamedEntry",
    "TakeoverEntry",
    "UnmatchedFillEntry",
    "UnmatchedOrderEntry",
    "UnmatchedRecordEntry",
    "VerdictEntry",
    "abandonment",
    "body_of",
    "gate_answer",
    "is_writer",
    "kind_of",
    "past_bounds",
    "record_of",
]

# The most bytes of a broker's answer an entry keeps. A longer one keeps its first part, with
# `cut` true.
RAW_LIMIT = 65_536
# The `reason` of an `in_doubt` entry whose broker's answer says nothing of the order, such as a
# rate limit or a server's error. Any other answer keeps the order in doubt.
UNKNOWN_ANSWER = "the broker's answer is unknown"
_WRITER = re.compile(r"[0-9a-f]{32}")
# A firing's id, drawn at random when the firing is first held.
_FIRING = re.compile(r"[0-9a-f]{32}")
# The most characters a person's reason keeps, and the form of the ARN STS gives a caller.
REASON_LIMIT = 1_000
_ARN = re.compile(r"arn:aws[a-z-]*:(iam|sts)::[0-9]{12}:[A-Za-z0-9+=,.@_/:-]{1,1900}")
# A pull's random value, as a named kill switch entry keeps it: lower case hex, 1 to 64 digits.
_NONCE = re.compile(r"[0-9a-f]{1,64}")
# The files a `close` names, by the names a `decision` entry gives them.
_CLOSE_INPUTS = frozenset({"snapshot", "constraints", "valuation"})
# How much of a value from outside a halt shows, since its reason is stored and sent.
_SHOWN = 80
# What an answer to a `row_cancel` comes to. Only `open` leaves the cancel pending.
ROW_OUTCOMES = ("settled", "refused", "open")
# The dependencies of the order path that each have a breaker: the broker, and the store that holds
# the lease and the journal. The order path reads its market data only through the store.
BREAKERS = ("broker", "store")
# Who a person says made the trade of the fills an `outside_fill` brings in. Only the broker's own
# trade starts a close.
SOURCE_BROKER = "broker"
SOURCES = (SOURCE_BROKER, "other")
# The kinds of a broker's own record that move the book's cash with no halt: the closed list.
# A kind may join it in a later release and never leave it, since every old entry still reads.
EXPLAINING = frozenset({RecordKind.FEE, RecordKind.INTEREST, RecordKind.DIVIDEND})


@dataclass(frozen=True)
class OpeningEntry:
    """The account's opening cash, flat. An account's entry 1 and no other."""

    account: str
    cash: Money


@dataclass(frozen=True)
class ReadEntry:
    """The stored file that holds a broker read, named before any value in it changes the journal.

    `at` is when the read was made.
    """

    stage: str
    decision_at: datetime
    ref: BlobRef
    at: datetime


@dataclass(frozen=True)
class DecisionEntry:
    """The whole target of every strategy and the orders planned from it, in order.

    - `off` names each strategy that was off.
    - `inputs` maps `snapshot`, `constraints`, `valuation`, `targets` and each
      strategy's `forecast/<strategy>` and `schedule/<strategy>` to its file.
    - `read` is the number of the `read` entry it was planned on, and `synced`
      that of the entry it was synced through.
    """

    deployment: str
    run: str
    decision_at: datetime
    targets: tuple[TargetPortfolio, ...]
    orders: tuple[OrderIntent, ...]
    off: tuple[str, ...]
    inputs: Mapping[str, BlobRef]
    read: int
    synced: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))


@dataclass(frozen=True)
class CloseEntry:
    """What one decision's send stage plans to close of a strategy the broker traded itself.

    Such a trade has no exit of its own: its strategy is off, and what it left
    was asked for by no decision. #152's second pull request writes one before
    any order of it, for each such strategy that still holds a position, and
    this release reads it first.

    - `deployment`, `run` and `decision_at` name the decision whose send stage
      plans it, whose own `decision` entry comes after it or never.
    - `strategy` is the one strategy it closes, and `fill` the number of the
      `outside_fill` entry that started the close.
    - `orders` holds one order for each leg still open, the larger first. Each
      goes out and ends on its own, so none of them is another's partner.
    - `inputs` maps `snapshot`, `constraints` and `valuation` to their files,
      and `read` and `synced` are what a `decision` entry's are.
    """

    deployment: str
    run: str
    decision_at: datetime
    strategy: str
    fill: int
    orders: tuple[OrderIntent, ...]
    inputs: Mapping[str, BlobRef]
    read: int
    synced: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))


@dataclass(frozen=True)
class IntentEntry:
    """One planned order, under the number of the entry that plans it.

    That entry is a `decision`, a `suite` or a `close`.
    """

    decision: int
    order: OrderIntent


@dataclass(frozen=True)
class VerdictEntry:
    """The gate's answer, and all it was handed but the order and the stress records.

    The verdict's `stress_move` is the one the check used, which a record can hold
    above the caps'.

    - `now` is the clock reading, `stop` the loss stop's state and
      `close_entry` the number of the `close` entry that plans the order, or
      `None` where another entry does.
    - `book` is the number of the entry before this one, whose view holds the
      book and the order the gate was handed.
    - `caps` is the canonical bytes of the parsed `HardCaps`, and
      `caps_sha256` the SHA-256 of the blob it was parsed from. The owner
      rewrites that blob, so its values are kept here. They are bytes the fold
      never decodes, so a cap added later leaves old entries readable.
    """

    client_order_id: str
    verdict: Verdict
    now: datetime
    stop: StopState
    close_entry: int | None
    book: int
    caps: bytes
    caps_sha256: str
    snapshot: BlobRef
    constraints: BlobRef
    valuation: BlobRef


@dataclass(frozen=True)
class AbandonedEntry:
    """Nothing was sent, and why."""

    client_order_id: str
    reason: str


@dataclass(frozen=True)
class SendingEntry:
    """The order may leave now."""

    client_order_id: str


@dataclass(frozen=True)
class AckEntry:
    """The broker has the order, with the bytes it sent."""

    client_order_id: str
    broker_order_id: str
    raw: bytes
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class RejectedEntry:
    """The broker refused the order."""

    client_order_id: str
    reason: str
    raw: bytes
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class InDoubtEntry:
    """No answer that settles the order, or one this release does not read.

    `raw` is `None` where no plain bytes came.
    """

    client_order_id: str
    reason: str
    raw: bytes | None
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class LostEntry:
    """The platform stopped waiting for an order in doubt, so whether it was sent is unproved.

    `read` is the number of the `read` entry whose file holds the whole order
    list that omitted it, asked for at or after the time `lost_from` in `orders.py`
    gives for the order's kind.
    """

    client_order_id: str
    read: int
    reason: str


@dataclass(frozen=True)
class FillEntry:
    """One fill, and the number of the `read` entry whose file holds it."""

    fill: Fill
    read: int


@dataclass(frozen=True)
class DisputedFillEntry:
    """A repeat of a fill whose content differs, kept beside the first."""

    fill: Fill
    read: int


@dataclass(frozen=True)
class ExpiredEntry:
    """The broker says the order ended with a part unfilled. `filled` is signed as fills are."""

    client_order_id: str
    filled: Quantity
    raw: bytes
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class CancelEntry:
    """A cancel of the order may leave now, journaled before the broker is asked.

    - `broker_order_id` is the id the journal acknowledged the order under, since
      the broker cancels by its own id alone.
    - `attempt` counts the `cancel` entries on the order, this one with them.
    - `cause` is the number of the entry that caused it, such as a pair's failing
      leg's newest entry, or for the kill switch's cancel the pull's read of the
      broker's open orders, or the journal's newest entry where none stands, or for
      its repeat of a lost cancel the lookup that showed the order working, which
      the kill switch's limit reads.
    """

    client_order_id: str
    broker_order_id: str
    attempt: int
    cause: int


@dataclass(frozen=True)
class CancelledEntry:
    """The broker says the order is cancelled. `filled` is signed as fills are.

    `answers` is the number of the `cancel` entry it answers.
    """

    client_order_id: str
    answers: int
    filled: Quantity
    raw: bytes
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class CancelRefusedEntry:
    """The broker refused the cancel, and its copy shows the order still working."""

    client_order_id: str
    answers: int
    reason: str
    raw: bytes
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class CancelAnswerEntry:
    """An answer to a cancel that settles nothing, or no answer, in the platform's own words.

    It is lost, cut, pending, not sent, filled first, or one that contradicts the
    record. `raw` is `None` where no plain bytes came.
    """

    client_order_id: str
    answers: int
    reason: str
    raw: bytes | None
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class RowCancelEntry:
    """A cancel by the broker's id alone of a row the broker lists, journaled before it is sent.

    Only the kill switch's pass writes one, for a row no cancel by client order
    id can reach, as `execution/switch.py` says: a row the journal does not
    hold, a row of an order the journal holds ended or `Lost`, and a row of an
    order a lookup leaves in doubt.

    - `broker_order_id` is the row's id, which the broker cancels by alone.
    - `client_order_id` names the order the journal holds in doubt that the row
      lists, and is `None` for any other row. The row does not count as that
      order's acknowledgment, so the order stays in doubt.
    - `read` is the number of the `read` entry whose list held the row.
    - `attempt` counts the `row_cancel` entries of the broker's id, this one
      with them.
    - `cause` is the number of the entry that caused it, the pull's read.
    """

    broker_order_id: str
    client_order_id: str | None
    read: int
    attempt: int
    cause: int


@dataclass(frozen=True)
class RowCancelAnswerEntry:
    """The broker's answer to a `row_cancel`, or a lookup of its id, in the platform's own words.

    It moves no order. `outcome` is one of `ROW_OUTCOMES`: `settled` where the
    broker's copy shows the order ended, `refused` where the broker refused the
    cancel and its copy shows the order working, and `open` for any other
    answer, such as one that is lost, pending, not sent or that contradicts the
    record, after which the cancel stays pending. `raw` is `None` where no plain
    bytes came.
    """

    answers: int
    outcome: str
    reason: str
    raw: bytes | None
    cut: bool
    received_at: datetime


@dataclass(frozen=True)
class OutsideRecordEntry:
    """A record the broker booked on its own, of a kind the closed list holds, which moves the cash.

    `read` is the number of the `read` entry whose file holds it.
    """

    record: BrokerRecord
    read: int


@dataclass(frozen=True)
class UnmatchedRecordEntry:
    """A record of the broker's that no rule lets reach the book, kept as it came.

    It moves nothing and holds the account. `reason` is the platform's own words
    for why, and holds none of the broker's.
    """

    record: BrokerRecord
    read: int
    reason: str


@dataclass(frozen=True)
class UnmatchedFillEntry:
    """A fill the journal cannot give to any order it sent, kept as it came.

    It moves nothing and holds the account. `reason` is the platform's own words.
    """

    fill: Fill
    read: int
    reason: str


@dataclass(frozen=True)
class OutsideFillEntry:
    """A person confirmed fills the platform did not send, and one strategy's book takes them in.

    `ithildin fill confirm` writes it, in a release after the one that first
    read it. It moves the strategy's positions and cash by each fill, at the quantity and
    price the broker gave, so the person supplies neither. That is why it is no
    `core.Correction`, and why `PERSON_KINDS` leaves it out though a person
    writes it.

    - `entries` are the numbers of the `unmatched_fill` entries it brings in,
      sorted.
    - `strategy` is the strategy whose book takes them.
    - `source` is one of `SOURCES`: `broker` for the broker's own trade, and
      `other` for any other.
    - `off` is the number of the `strategy_off` entry of the switch-off that
      stands, because a trade at the broker leaves its strategy off until a
      person switches it on.
    - `record` is the SHA-256 of the owner's blob, at
      `accounts/<account>/releases/<sha256>.json`. The entry counts only while
      that blob names the same account, entries, strategy and source, which
      `core.unconfirmed` reads.
    - `reason` is the person's account of why, and `by` the ARN STS gave for
      the login that ran the command.
    """

    entries: tuple[int, ...]
    strategy: str
    source: str
    off: int
    record: str
    reason: str
    by: str


@dataclass(frozen=True)
class UnmatchedOrderEntry:
    """An order the broker lists open under an id no `ack` mapped, kept as it came.

    It moves nothing and holds the account. `reason` is the platform's own words.
    """

    order: BrokerOrder
    read: int
    reason: str


@dataclass(frozen=True)
class StopFiredEntry:
    """The account's loss stop fired, and holds until a person clears it.

    docs/architecture/06-runtime.md's `#### What happens when the stop fires`
    gives the rules the fold applies to the three kinds of the stop.

    - `firing` is drawn at random when the firing is first held, and the blob
      at `accounts/<account>/stop.json` holds it too. Two firings on one
      reading are then two blobs, with two tags.
    - `reading` is the day's loss past its stop, or `None` for a firing with
      no reading, where `reason` says why.
    - `deployment`, `run` and `decision_at` name the decision it was read at,
      and are all `None` for a blob that names none.
    """

    firing: str
    deployment: str | None
    run: str | None
    decision_at: datetime | None
    reading: LossReading | None
    reason: str


@dataclass(frozen=True)
class StopStoredEntry:
    """The blob with the tag `etag` holds the firing at entry `fired`."""

    fired: int
    etag: str


@dataclass(frozen=True)
class StopClearedEntry:
    """A person cleared the firing at entry `fired`, whose blob is then deleted.

    `reason` is the person's account of why the stop may be left behind, and
    `by` is the ARN AWS's STS gave for the login that ran `ithildin stop clear`.
    """

    fired: int
    reason: str
    by: str


@dataclass(frozen=True)
class PauseEntry:
    """A run that stopped with no clean-shutdown record, journaled as a pause of the account.

    The supervisor writes it once, after the halt blob of each strategy it
    holds, so a crash between the two leaves halts that a rerun finds. It moves
    no order and changes nothing in the book.

    - `run` is the run that stopped uncleanly, in `deployment`.
    - `since` is the run's last decision this journal records, or `None` where
      it records none, which is where the pause runs from.
    - `strategies` names each strategy held, in sorted order.
    - `reason` says why the stop counts as unclean.
    - `boots` names, in sorted order, the boot name of each failed read of
      the run's start records that a start held for, or the boot of a start
      that was the session's unplanned replacement past its limit, and `ended`
      says whether the run had ended. A pause journaled before 2026-12-15 may name the
      boots of machines a start then judged lost, and reads the same way. A
      pause covers only what it names: one written while the run still went
      on covers those boots and not the run's own end, so a later unclean end
      or another failed read is paused again.
    """

    deployment: str
    run: str
    since: datetime | None
    strategies: tuple[str, ...]
    reason: str
    boots: tuple[str, ...]
    ended: bool


@dataclass(frozen=True)
class TakeoverEntry:
    """A take of the account's lease that another holder may still act under, journaled first.

    `execution/lease.py` gives the rules. A take writes one when the lease it read
    had expired unrenewed at any tag but the one its process kept, or carried a
    takeover still owed, before it acts.

    - `tag` is the lease's tag the take rewrote, and `count` the count it wrote.
    - `holder` names the handler the takeover is owed from: the one whose lease
      ran out, or the one an earlier takeover left owed was owed from. It is
      `None` only after a person's clear.
    - `expired` is when that holder's lease ran out, or `None` after a clear.
    - `orders` names the broker's order list the take read and stored, from `since`.
    - `late` names each order that had a `sending` and no answer here, `Sending`
      or `InDoubt`, and that the list omits. An older holder may still send one,
      so the book refuses any `ack` for it, as a late order under an older lease.
    """

    tag: str
    count: int
    holder: str | None
    expired: datetime | None
    since: datetime
    orders: BlobRef
    late: tuple[str, ...]


@dataclass(frozen=True)
class SwitchDoneEntry:
    """The kill switch's cancels are done, for the pull its blob's tag and stored time name.

    The execution worker journals it only when a read of the broker listed no
    open order and the journal held no order that had not ended, as
    `execution/switch.py` says.

    - `switch` is the tag of the switch's blob the pass read.
    - `pulled_at` is when the store says it stored that blob. Two pulls of the
      same bytes can share a tag, as S3's is the MD5 of a body stored in one part,
      and the time tells them apart. Two such pulls within one second, the time's
      grain, read as one pull.
    - `read` is the number of the `read` entry whose list held no open order.
    """

    switch: str
    pulled_at: datetime
    read: int


@dataclass(frozen=True)
class ClearEntry:
    """A person cleared one firing of a halt, which the release test reads.

    `core.release` gives the test. The entry alone releases the firing only on
    an account whose hard caps set `release_needs_blob` to `false`. Elsewhere it
    also needs the owner's release blob that `release` names.

    - `firing` is the firing's id: an account halt's name, `<strategy>/<name>`
      for a strategy halt, or the number, in decimal, of an unmatched entry or
      of a fill in dispute.
    - `release` is the SHA-256 of the release blob under the account's
      `releases/` prefix, or `None` where the clear names none.
    - `reason` is the person's account of why the halt may be left behind.
    - `by` is the ARN AWS's STS gave for the login that ran `ithildin halt clear`.

    The fold keeps every `clear`, so a second one that names the same firing
    and release blob changes nothing the test reads, and one naming another
    release blob stands beside the first. It keeps one for a firing it knows
    nothing of, which releases nothing that does not stand, and an unmatched
    entry or a fill in dispute counts only the clears journaled after it.
    `runtime.ithildin`'s `halt clear` builds one, and so does
    `runtime.supervisor.retiring` for a retired strategy's halt, once the first
    session of a newer registration's sample has come, with that opening's person as `by`.
    """

    firing: str
    release: str | None
    reason: str
    by: str


@dataclass(frozen=True)
class SwitchPullEntry:
    """A person pulled the account's kill switch, the pull its blob's tag and stored time name.

    It moves nothing in the book, because the blob is what stops trading, and
    the entry only records it. The fold reads it one release before #352's
    `switch pull` writes it.

    - `switch` and `pulled_at` name the pull as `switch_done` names it: the
      tag of the blob the command wrote, and when the store says it stored it.
    - `reason` is the person's account of why, and `by` the ARN STS gave for
      the login that ran the command.
    """

    switch: str
    pulled_at: datetime
    reason: str
    by: str


@dataclass(frozen=True)
class SwitchClearEntry:
    """A person cleared the kill switch's pull that `switch` and `pulled_at` name.

    The command journals it before it deletes the blob on that tag, so a pull
    that lands after the command's read keeps the switch set. It moves nothing
    in the book.
    """

    switch: str
    pulled_at: datetime
    reason: str
    by: str


@dataclass(frozen=True)
class SwitchPullNamedEntry:
    """A person pulled the account's kill switch under a name, as one entry among others.

    #533's `switch pull` writes it, and this release reads it first. It moves
    nothing in the book, because the blob is what stops trading.
    `journal/switch.py`'s fold reads it to say which entries stand.

    - `switch` and `pulled_at` name the version the command wrote, as
      `switch_done` names a pull.
    - `name` is the entry's name, in the form `core.is_switch_name` takes, and
      never `unnamed`, the name the pulls from before named entries stand under.
    - `nonce` is the pull's random value, in lower case hex, which a retry of
      the same run recognises its entry by.
    - `created` is true only where the command's own write created the blob
      and `switch` names the version that write made, so nothing stood before
      it. Where the read back finds a version another cause wrote over it,
      `created` is false, since a pull stored between the two still stands.
    - `reason` is the person's account of why, and `by` the ARN STS gave for
      the login that ran the command.

    A retry recognises its entry by `(switch, pulled_at, name, nonce)`, since
    two pulls under one name can read back and journal the same version.
    """

    switch: str
    pulled_at: datetime
    name: str
    nonce: str
    created: bool
    reason: str
    by: str


@dataclass(frozen=True)
class SwitchClearNamedEntry:
    """A person cleared the switch's entry `name`, on the version `switch` and `pulled_at` name.

    #533's `switch clear` writes it before it rewrites the blob without the
    entry or deletes it, and this release reads it first. It moves nothing in
    the book. `nonce` is the newest random value the entry held when the
    command read it, in lower case hex. For a body from before named entries
    that held no lower case hex value of its own, such as one written by
    hand, that is the first 32 hex digits of the body's SHA-256. The format
    admits an empty one, for #554's clear of every entry to name a pull whose
    random value nothing records, and no clear this release writes holds one.
    A retry recognises its entry by `(switch, pulled_at,
    name)`.
    """

    switch: str
    pulled_at: datetime
    name: str
    nonce: str
    reason: str
    by: str


@dataclass(frozen=True)
class StrategyOffEntry:
    """A person switched one strategy off, by the `off.json` its tag and stored time name.

    The storage port names a blob by its tag and stored time and names no S3
    version, so the firing a sort keys on is named that way, as a pull is. It
    moves nothing in the book, because the send reads the blob before each
    order.
    """

    strategy: str
    off: str
    stored_at: datetime
    reason: str
    by: str


@dataclass(frozen=True)
class StrategyOnEntry:
    """A person switched one strategy back on, naming the `off.json` it then deletes.

    The command journals it before the delete, which carries `If-Match` on
    `off`, so a switch-off that lands after its read keeps the strategy off.
    """

    strategy: str
    off: str
    stored_at: datetime
    reason: str
    by: str


@dataclass(frozen=True)
class HoldEntry:
    """A halt that holds the account until a person clears it, stored in its halts folder.

    `core.holding` says which faults hold. The blob in the account's halts
    folder is what every later decision reads, and this entry is its record in
    the journal, written after the blob.

    - `firing` is the halt's name, `<component>-<cause>-<timestamp>-<count>`,
      which is the firing a `clear` names to release it.
    - `reason` is why it holds, as the halt that wrote it says, or that recover
      found the blob with no entry.

    The fold keeps the first entry of each firing by its number, so a second
    one, such as two stages finding one blob could write, changes nothing. Only
    execution with a broker writes one.
    """

    firing: str
    reason: str


@dataclass(frozen=True)
class BreakerReleaseEntry:
    """A breaker on the order path closed, and released the halt it stored, in one session.

    `execution/breaker.py` writes it, from #511's second release, and the
    release before it reads it first, so a pin back still reads what the
    journal holds. It moves no order and nothing in the book. The breaker's own
    halt is what stops new work, and this entry is the record
    each release is counted by, since a breaker's count of failures lives in
    its process and a restart forgets it.

    - `breaker` names the breaker, one of `BREAKERS`.
    - `deployment` and `run` name the session whose releases it counts.
    - `count` is this release's number among that breaker's releases in the
      session, from 1.
    - `opened_at` is when the breaker first opened after its last release in
      the session, or after the session began, in UTC. A failed probe opens
      it again without moving `opened_at`, so `opened_at` to the entry's
      `built_at` spans the whole outage the release ends.
    - `clear` is the number of the `clear` entry that let this release go past
      the session's count, or `None` for a release inside it. One clear allows
      one release.
    - `reason` names the failures that opened the breaker and the read that
      closed it.

    A retry after a record that failed takes as its own only an entry equal
    to it in every field and written by its own journal's writer, so another
    instance's entry of the same count is never taken for it. The journal
    takes an entry only right after the view it was decided on, so a writer
    that decides each release on its own view leaves no second entry of one
    key, `(breaker, deployment, run, count)`. The view keeps every entry, a
    second of one key included. Every entry counts as a release, and a second
    entry of one key pages once, as `execution/breaker.py` says.
    """

    breaker: str
    deployment: str
    run: str
    count: int
    opened_at: datetime
    clear: int | None
    reason: str


@dataclass(frozen=True)
class SampleOpenedEntry:
    """A registered sample opened, from which the strategy's paper run starts to count.

    `ithildin sample open` is to write it, which #914 builds, and this release
    reads it first. It moves no order and nothing in the book.

    - `registration` names the registration, and `registration_sha256` is the
      SHA-256 of its file's bytes in the release that opened it.
    - `strategy` is the strategy the registration names, and `decision_path`
      the version of its decision path at the opening, which covers the
      strategy's own size and limits.
    - `session` is the first session the sample counts.
    - `caps` is the canonical bytes of the parsed `HardCaps`, the owner's
      limits and stress move in force, and `caps_sha256` the SHA-256 of the
      blob they were parsed from, as a `verdict` keeps both. The fold never
      decodes them.
    - `by` is the ARN AWS's STS gave for the login that opened it.
    """

    registration: str
    registration_sha256: str
    strategy: str
    decision_path: str
    session: date
    caps: bytes
    caps_sha256: str
    by: str


@dataclass(frozen=True)
class SampleEndedEntry:
    """The end of the sample opened at entry `opened`, and what ended it.

    `runtime.supervisor.retiring` writes it. `cause` is one word, such as
    `retired`, and `reason` says it in a sentence. It moves no order and nothing
    in the book.
    """

    opened: int
    cause: str
    reason: str


@dataclass(frozen=True)
class SuiteEntry:
    """A contract-suite run the owner started by hand, and the orders it plans, in order.

    Its orders belong to no strategy. Each carries `core.SUITE` where a
    strategy's name goes, and the run's UTC second where a decision's time goes,
    so the fold keeps them out of every strategy's book. docs/design.md's
    `### Orders the platform did not send` says why.

    - `deployment` and `run` name the session's run whose stores the run's
      records go under.
    - `started_at` is the run's UTC second, which its orders' ids carry.
    - `decision` is the number of the session's `decision` entry whose
      snapshot and V the gate reads for each order, since a quote and V exist
      only as a decision's files.
    - `stress` names the strategy whose stress record holds the hard caps for
      its orders, since no record is of a suite.
    """

    deployment: str
    run: str
    started_at: datetime
    decision: int
    orders: tuple[OrderIntent, ...]
    stress: str


@dataclass(frozen=True)
class SuiteEndEntry:
    """A suite run's clean-shutdown record, as `core.RunStop` is a session's.

    - `run` is the number of the run's `suite` entry.
    - `released` is false where the run wrote it at its own end, and true where
      a person released a run that ended without one, once each of its orders
      had ended.
    - `reason` says how the run ended, or why a person released it.

    A later run starts only once every earlier one has one. The fold keeps the
    first of each run by its number, so a release run twice changes nothing.
    """

    run: int
    released: bool
    reason: str


Record = (
    OpeningEntry
    | ReadEntry
    | DecisionEntry
    | CloseEntry
    | IntentEntry
    | VerdictEntry
    | AbandonedEntry
    | SendingEntry
    | AckEntry
    | RejectedEntry
    | InDoubtEntry
    | LostEntry
    | FillEntry
    | DisputedFillEntry
    | ExpiredEntry
    | OutsideRecordEntry
    | UnmatchedRecordEntry
    | UnmatchedFillEntry
    | UnmatchedOrderEntry
    | OutsideFillEntry
    | StopFiredEntry
    | StopStoredEntry
    | StopClearedEntry
    | PauseEntry
    | TakeoverEntry
    | CancelEntry
    | CancelledEntry
    | CancelRefusedEntry
    | CancelAnswerEntry
    | RowCancelEntry
    | RowCancelAnswerEntry
    | SwitchDoneEntry
    | ClearEntry
    | HoldEntry
    | SwitchPullEntry
    | SwitchClearEntry
    | StrategyOffEntry
    | StrategyOnEntry
    | SwitchPullNamedEntry
    | SwitchClearNamedEntry
    | SuiteEntry
    | SuiteEndEntry
    | BreakerReleaseEntry
    | SampleOpenedEntry
    | SampleEndedEntry
)

KINDS: Mapping[str, type] = MappingProxyType(
    {
        "opening": OpeningEntry,
        "read": ReadEntry,
        "decision": DecisionEntry,
        "intent": IntentEntry,
        "verdict": VerdictEntry,
        "abandoned": AbandonedEntry,
        "sending": SendingEntry,
        "ack": AckEntry,
        "rejected": RejectedEntry,
        "in_doubt": InDoubtEntry,
        "fill": FillEntry,
        "disputed_fill": DisputedFillEntry,
        "expired": ExpiredEntry,
        "outside_record": OutsideRecordEntry,
        "unmatched_record": UnmatchedRecordEntry,
        "unmatched_fill": UnmatchedFillEntry,
        "unmatched_order": UnmatchedOrderEntry,
        "lost": LostEntry,
        "stop_fired": StopFiredEntry,
        "stop_stored": StopStoredEntry,
        "stop_cleared": StopClearedEntry,
        "pause": PauseEntry,
        "takeover": TakeoverEntry,
        "cancel": CancelEntry,
        "cancelled": CancelledEntry,
        "cancel_refused": CancelRefusedEntry,
        "cancel_answer": CancelAnswerEntry,
        "row_cancel": RowCancelEntry,
        "row_cancel_answer": RowCancelAnswerEntry,
        "switch_done": SwitchDoneEntry,
        "clear": ClearEntry,
        "hold": HoldEntry,
        "switch_pull": SwitchPullEntry,
        "switch_clear": SwitchClearEntry,
        "strategy_off": StrategyOffEntry,
        "strategy_on": StrategyOnEntry,
        "switch_pull_named": SwitchPullNamedEntry,
        "switch_clear_named": SwitchClearNamedEntry,
        "suite": SuiteEntry,
        "suite_end": SuiteEndEntry,
        "breaker_release": BreakerReleaseEntry,
        "outside_fill": OutsideFillEntry,
        "close": CloseEntry,
        "sample_opened": SampleOpenedEntry,
        "sample_ended": SampleEndedEntry,
    }
)
# The kinds only a person writes that move no book recover stored, and the one list of them. The
# fold keeps each in `View.persons`, which the send's check for another writer lets through, and
# each carries `by`. `outside_fill` is a person's too, and it moves the book, so it is not here and
# that check halts on it.
PERSON_KINDS: tuple[type, ...] = (
    ClearEntry,
    StopClearedEntry,
    SwitchPullEntry,
    SwitchClearEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    SwitchPullNamedEntry,
    SwitchClearNamedEntry,
    SampleOpenedEntry,
)
_NAMES: Mapping[type, str] = MappingProxyType({kind: name for name, kind in KINDS.items()})


def kind_of(record: object) -> str:
    """The name a record's kind is written under."""
    name = _NAMES.get(type(record))
    if name is None:
        raise TypeError(f"a {type(record).__name__} is no journal entry's record")
    return name


def is_writer(value: object) -> bool:
    """Whether `value` names a writer: 32 lower case hex characters, which say nothing else."""
    return isinstance(value, str) and _WRITER.fullmatch(value) is not None


def body_of(record: Record, writer: str) -> dict[str, object]:
    """A record as an entry's body: its canonical JSON object, its kind's name and its writer."""
    name = kind_of(record)
    return {**json.loads(encode(record)), "kind": name, "writer": writer}


def record_of(entry: JournalEntry) -> Record:
    """The record an entry's body holds, or a halt naming the entry and its kind."""
    body = dict(entry.body)
    name, writer = body.pop("kind", None), body.pop("writer", None)
    kind = KINDS.get(name) if isinstance(name, str) else None
    if kind is None:
        raise Halt(f"entry {entry.seq} is of the kind {name!r}, which this release does not read")
    if not is_writer(writer):
        raise Halt(f"entry {entry.seq}, of the kind {name}, has the writer {writer!r}, no writer")
    try:
        record = decode(encode(body), kind)
    except CodecError as error:
        raise Halt(f"entry {entry.seq} is not of its kind {name}: {error}") from None
    for past in _past_bounds(record):
        raise Halt(f"entry {entry.seq} is past a bound of its kind {name}: {past}")
    return record


def past_bounds(record: Record) -> tuple[str, ...]:
    """Each bound of its kind's fields that a record is past, which `record_of` halts on.

    A writer asks it before it builds an entry, so what the journal refuses is
    said in one place.
    """
    return tuple(_past_bounds(record))


def _past_bounds(record: Record) -> Iterator[str]:
    """Each bound of a kind's fields that this record is past."""
    raw = getattr(record, "raw", None)
    if raw is not None and len(raw) > RAW_LIMIT:
        yield f"raw has {len(raw)} bytes, more than {RAW_LIMIT}"
    match record:
        case AckEntry():
            yield from _broker_ids(("the broker's order id", record.broker_order_id))
        case CancelEntry():
            yield from _broker_ids(("the broker's order id", record.broker_order_id))
            if record.attempt < 1:
                yield f"it names the attempt {record.attempt}, which no cancel is"
            if record.cause < 1:
                yield f"it names entry {record.cause} as its cause, which no journal holds"
        case RowCancelEntry():
            yield from _broker_ids(("the broker's order id", record.broker_order_id))
            if record.attempt < 1:
                yield f"it names the attempt {record.attempt}, which no cancel is"
            if record.cause < 1:
                yield f"it names entry {record.cause} as its cause, which no journal holds"
            if record.read < 1:
                yield f"it names entry {record.read}, which no journal holds"
        case RowCancelAnswerEntry():
            if record.answers < 1:
                yield f"it answers entry {record.answers}, which no journal holds"
            if record.outcome not in ROW_OUTCOMES:
                yield "its outcome is none of settled, refused or open"
        case CancelledEntry() | CancelRefusedEntry() | CancelAnswerEntry():
            if record.answers < 1:
                yield f"it answers entry {record.answers}, which no journal holds"
        case FillEntry(fill):
            yield from _fill_ids(fill)
            if fill.price <= 0:
                yield f"the fill {fill.fill_id} has a price of {fill.price}, not above zero"
            if fill.qty == 0:
                yield f"the fill {fill.fill_id} is for zero shares"
            if fill.correction_id is not None:
                # Nothing of the broker's text is said. A person reads it in the stored read.
                yield f"the fill {fill.fill_id} carries a correction's id"
        case DisputedFillEntry(fill):
            # A dispute moves nothing, so it keeps what came, such as a fill
            # sent again for zero shares.
            yield from _fill_ids(fill)
        case OutsideRecordEntry(kept):
            yield from _broker_ids(("the record's id", kept.record_id))
            if kept.kind not in EXPLAINING:
                yield f"the record {kept.record_id} is a {kept.kind}, which no rule lets move cash"
            if kept.amount == 0:
                yield f"the record {kept.record_id} moves no cash"
            if kept.instrument is not None and not shows_instrument(kept.instrument):
                yield f"the record {kept.record_id} names an instrument whose name is none"
        case UnmatchedRecordEntry(kept):
            yield from _broker_ids(("the record's id", kept.record_id))
        case UnmatchedFillEntry(fill):
            # It moves nothing, so it keeps what came, as a dispute does.
            yield from _fill_ids(fill)
        case OutsideFillEntry():
            if not record.entries:
                yield "it brings in no fill"
            elif record.entries[0] < 1 or list(record.entries) != sorted(set(record.entries)):
                yield "the entries it brings in are not sorted numbers of entries, each named once"
            if not is_name(record.strategy) or record.strategy == SUITE:
                yield "it names no strategy whose book takes the fills"
            if record.source not in SOURCES:
                yield "its source is neither broker nor other"
            if record.off < 1:
                yield f"it names entry {record.off}, which no journal holds"
            if not is_sha256(record.record):
                yield "it names no SHA-256 of the owner's record"
            yield from _person(record.reason, record.by)
        case UnmatchedOrderEntry(order):
            yield from _broker_ids(("the broker's order id", order.broker_order_id))
        case ReadEntry():
            yield from _blobs(record.ref)
        case DecisionEntry():
            yield from _shares(*record.orders)
            yield from _blobs(*record.inputs.values())
        case CloseEntry():
            yield from _shares(*record.orders)
            if not record.orders:
                yield "it plans no order"
            if not is_name(record.strategy) or record.strategy == SUITE:
                yield "it names no strategy to close"
            if record.fill < 1:
                yield f"it names entry {record.fill}, which no journal holds"
            if set(record.inputs) != _CLOSE_INPUTS:
                yield "its inputs are not a snapshot, the constraints and a valuation"
            yield from _blobs(*record.inputs.values())
        case IntentEntry():
            yield from _shares(record.order)
        case SuiteEntry():
            yield from _shares(*record.orders)
            if not record.orders:
                yield "it plans no order"
            if not is_name(record.stress) or record.stress == SUITE:
                yield "it names no strategy whose stress record stands behind its orders"
            if record.started_at.microsecond:
                yield "its start carries a fraction of a second, which no order id holds"
            if record.decision < 1:
                yield f"it names entry {record.decision}, which no journal holds"
        case SuiteEndEntry():
            if record.run < 1:
                yield f"it names entry {record.run}, which no journal holds"
            if not record.reason:
                yield "it gives no reason"
            elif len(record.reason) > REASON_LIMIT:
                yield f"its reason has {len(record.reason)} characters, more than {REASON_LIMIT}"
        case PauseEntry():
            if list(record.strategies) != sorted(set(record.strategies)):
                yield "the strategies held are not sorted, or one is named twice"
            if record.since is not None and record.since.utcoffset() != timedelta(0):
                yield "the pause's start is not a time in UTC"
            if list(record.boots) != sorted(set(record.boots)):
                yield "the boots covered are not sorted, or one is named twice"
            if record.ended == bool(record.boots):
                yield "a pause covers either the run's end or the boots it names"
        case VerdictEntry():
            yield from _blobs(record.snapshot, record.constraints, record.valuation)
            if not record.caps or not is_sha256(record.caps_sha256):
                yield "the caps are empty, or their SHA-256 is none"
        case StopFiredEntry():
            if _FIRING.fullmatch(record.firing) is None:
                yield "the firing's id is not 32 lower case hex characters"
            named = (record.deployment, record.run, record.decision_at)
            if any(part is None for part in named) and any(part is not None for part in named):
                yield "it names a part of a decision and not the whole of one"
            if record.decision_at is not None and record.decision_at.utcoffset() != timedelta(0):
                yield "the decision's time is not in UTC"
            if not record.reason:
                yield "it gives no reason"
            if record.reading is not None and not record.reading.past:
                yield "its reading is not past its stop"
        case StopStoredEntry() | StopClearedEntry():
            if record.fired < 1:
                yield f"it names entry {record.fired}, which no journal holds"
            if isinstance(record, StopStoredEntry) and not record.etag:
                yield "it names no tag"
            if isinstance(record, StopClearedEntry):
                yield from _person(record.reason, record.by)
        case SwitchDoneEntry():
            # The codec already refuses a `pulled_at` that is not a UTC time.
            if not record.switch:
                yield "it names no tag"
            if record.read < 1:
                yield f"it names entry {record.read}, which no journal holds"
        case ClearEntry():
            if not is_firing(record.firing):
                yield "it names no firing's id"
            if record.release is not None and not is_sha256(record.release):
                yield "its release blob's SHA-256 is none"
            yield from _person(record.reason, record.by)
        case SwitchPullEntry() | SwitchClearEntry():
            if not record.switch:
                yield "it names no tag"
            yield from _person(record.reason, record.by)
        case SwitchPullNamedEntry() | SwitchClearNamedEntry():
            # A runtime role may create any kind under the account's journal, so a name or a
            # nonce holding a newline or a shell character could otherwise reach `status` and a
            # command the tool prints. Neither is shown, since it could be any text.
            if not record.switch:
                yield "it names no tag"
            if record.pulled_at.microsecond:
                # The fold orders versions by stored time to the second, so a time finer than
                # the store gives would never meet the version a clear names in its second.
                yield "its stored time is not a whole second"
            if not is_switch_name(record.name):
                yield "its name is not 1 to 64 lowercase letters, digits and hyphens"
            elif isinstance(record, SwitchPullNamedEntry) and record.name == UNNAMED:
                # `unnamed` holds the pulls from before named entries, which a person clears by
                # that name. A pull under it would be cleared with them, and by today's clear.
                yield "its name is the one the pulls from before named entries stand under"
            if isinstance(record, SwitchClearNamedEntry) and not record.nonce:
                # #554's clear of every entry may name a pull whose random value nothing
                # records, such as one only an old `switch_pull` names, and says so rather than
                # invent one. No clear this release writes is empty.
                pass
            elif _NONCE.fullmatch(record.nonce) is None:
                yield "its nonce is not 1 to 64 lower case hex digits"
            yield from _person(record.reason, record.by)
        case StrategyOffEntry() | StrategyOnEntry():
            if not is_name(record.strategy):
                yield "it names no strategy"
            if not record.off:
                yield "it names no tag"
            yield from _person(record.reason, record.by)
        case HoldEntry():
            if not is_halt_firing(record.firing) or "/" in record.firing:
                yield "it names no account halt's firing"
            if not record.reason:
                yield "it gives no reason"
        case BreakerReleaseEntry():
            if record.breaker not in BREAKERS:
                yield "it names no breaker of the order path's"
            if not is_name(record.deployment) or not is_name(record.run):
                yield "it names no session's deployment and run"
            if record.count < 1:
                yield f"it names the count {record.count}, which no release is"
            if record.clear is not None and record.clear < 1:
                yield f"it names entry {record.clear}, which no journal holds"
            if not record.reason:
                yield "it gives no reason"
            elif len(record.reason) > REASON_LIMIT:
                yield f"its reason has {len(record.reason)} characters, more than {REASON_LIMIT}"
        case SampleOpenedEntry():
            if not is_registration_name(record.registration):
                yield "it names no registration"
            if not is_sha256(record.registration_sha256):
                yield "its registration's SHA-256 is none"
            if not is_name(record.strategy) or record.strategy == SUITE:
                yield "it names no strategy whose sample opens"
            if not is_sha256(record.decision_path):
                yield "its decision path's version is no SHA-256"
            if not record.caps or not is_sha256(record.caps_sha256):
                yield "the caps are empty, or their SHA-256 is none"
            yield from _caller(record.by)
        case SampleEndedEntry():
            if record.opened < 1:
                yield f"it names entry {record.opened}, which no journal holds"
            if not is_end_cause(record.cause):
                yield "its cause is not one word in lower case"
            if not record.reason:
                yield "it gives no reason"
            elif len(record.reason) > REASON_LIMIT:
                yield f"its reason has {len(record.reason)} characters, more than {REASON_LIMIT}"
        case TakeoverEntry():
            yield from _blobs(record.orders)
            if not record.tag:
                yield "it names no tag"
            if record.count < 1:
                yield f"it names the count {record.count}, which no rewrite writes"
            if list(record.late) != sorted(set(record.late)):
                yield "the late orders are not sorted, or one is named twice"
            if (record.holder is None) != (record.expired is None):
                yield "it names a holder and no expiry, or an expiry and no holder"
        case _:
            pass


def _person(reason: str, by: str) -> Iterator[str]:
    """The bounds of what a person's entry says: a reason, and the caller's ARN."""
    if not reason:
        yield "it gives no reason"
    elif len(reason) > REASON_LIMIT:
        yield f"its reason has {len(reason)} characters, more than {REASON_LIMIT}"
    yield from _caller(by)


def _caller(by: str) -> Iterator[str]:
    if _ARN.fullmatch(by) is None:
        yield "it names no caller's ARN"


def _fill_ids(fill: Fill) -> Iterator[str]:
    yield from _broker_ids(
        ("the fill's id", fill.fill_id), ("the broker's order id", fill.broker_order_id)
    )


def _broker_ids(*named: tuple[str, str]) -> Iterator[str]:
    # The id is not shown, since it could be any text of a broker's.
    for field, value in named:
        if not is_broker_id(value):
            yield f"{field} is not a broker's id"


def shown(value: str) -> str:
    """The start of a key, as a halt shows it."""
    return repr(value[:_SHOWN])


def named(instrument: object) -> str:
    """An instrument as a halt shows it, where it is a name and no other text."""
    if shows_instrument(instrument):
        return repr(instrument)
    return "an instrument whose name is none"


def _blobs(*refs: BlobRef) -> Iterator[str]:
    for ref in refs:
        if not ref.key or not is_sha256(ref.sha256):
            yield f"the key {shown(ref.key)} and SHA-256 {shown(ref.sha256)} name no blob"


def _shares(*orders: OrderIntent) -> Iterator[str]:
    for order in orders:
        if order.qty == 0:
            yield f"the order {order.client_order_id} is for zero shares"


@dataclass(frozen=True)
class GateAnswer:
    """What a `verdict` entry says the gate answered, for a reader outside the order path.

    `stop` is the loss stop's state the gate was handed.
    """

    client_order_id: str
    approved: bool
    caps_sha256: str
    stop: StopState = StopState.ABSENT


def gate_answer(record: Record) -> GateAnswer | None:
    """The gate's answer a `verdict` entry records, or `None` for an entry of any other kind.

    A reader outside the order path, such as monitoring's comparison with a replay, reads the
    answer here, so it names no entry kind the order path alone records.
    """
    if not isinstance(record, VerdictEntry):
        return None
    return GateAnswer(
        record.client_order_id, record.verdict.approved, record.caps_sha256, record.stop
    )


def abandonment(record: Record) -> tuple[str, str] | None:
    """The order and the reason an `abandoned` entry records, or `None` for any other kind."""
    if not isinstance(record, AbandonedEntry):
        return None
    return record.client_order_id, record.reason
