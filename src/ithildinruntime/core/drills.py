"""A drill's record, and the drills a person records with `ithildin drill record`.

docs/halts-and-drills.md's `### How a drill counts toward a gate` says what a
record holds and when it passes. A gate reads these records later, so their
format is written here once and kept.

1. **One record per drill run.** It names the row of halts-and-drills.md the
   drill ran, the row's gate, the environment, the deployment and the session
   the drill ran in, the digest that session's plan names, the strategy bundle
   the plan names where it names one, the UTC time it was
   recorded, whether the row's expected outcome held, and for a row that sends
   a push or an email, whether each arrived. It also names who recorded it, by
   the ARN AWS's STS gives the login, and what was seen, in a line that holds
   no address, account id, ARN, instance id, queue URL, ping id, boot id, topic
   name or IAM user's name.
2. **Create-only.** Each record is a blob of its own at
   `drills/<drill>/<UTC time>.json`, written only where no blob stands, so a
   failed run is never written over by a passing one.
3. **Only the drills a part has built steps for.** `DRILLS` lists each drill
   the tool records, by a short name, with its row's exact words and gate, and
   `tests/test_drills.py` fails a row the doc does not hold with that gate. A
   part that writes the steps of another row adds it here.

`OPENING_ALARMS` lists each alarm that must exist before a registered sample opens on
paper, which `ithildin sample open` reads, and `tests/test_drills.py` holds it to the rows
of two of that page's tables. `core.PAGE_ROUTES` lists the ways those alarms reach the phone.

`read_move_drill` reads the blob a person writes to plant one move flag in
shadow's data, which shadow's data worker reads. It lives here, beside the
drills a person records, because shadow's data worker may not import the
broker's code, as `tests/test_order_sweep.py` checks. The broker's own faults
blob is read by `execution.brokers.faults.read_drill`. Both readers take a time
through `utc_z_time`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import ClassVar

from .codec import CodecError, decode
from .names import is_sha256
from .records import InstrumentId, _Record

__all__ = [
    "DRILLS",
    "DRILL_RECORD_FORMAT",
    "BUNDLE_DRILL_RECORD_FORMAT",
    "MOVE_DRILL_FORMAT",
    "OPENING_ALARMS",
    "BundleDrillRecord",
    "Drill",
    "DrillRecord",
    "MoveDrill",
    "OpeningAlarm",
    "read_drill_record",
    "read_move_drill",
    "utc_z_time",
]

DRILL_RECORD_FORMAT = 1
# 2 adds the strategy bundle the session ran, by its SHA-256. Only a drill of a session on a bundle
# is written in it, as only such a session's plan is in format 3.
BUNDLE_DRILL_RECORD_FORMAT = 2


@dataclass(frozen=True)
class Drill:
    """One row of halts-and-drills.md a person drills, and what its record must say."""

    row: str
    gate: str
    # Whether the record says if a push arrived: a row with an alarm, the push topic's, and the
    # strategy bundle's, whose steps expect another row's page.
    push: bool
    # Whether the record says if an email arrived, on the rows the doc names for it.
    email: bool = False


@dataclass(frozen=True)
class DrillRecord(_Record):
    """What one run of a drill showed, in the environment whose bucket holds it."""

    format: int
    drill: str
    row: str
    gate: str
    environment: str
    # The deployment whose plan names the digest, since one bucket can hold several.
    deployment: str
    # The session the drill ran in, by its date, and the digest that session's plan names.
    session: str
    digest: str
    # When the record was written, in UTC.
    at: datetime
    # Whether the row's expected outcome was asserted and held.
    held: bool
    # Whether the push arrived, or None on a row that sends none.
    push: bool | None
    # Whether the email arrived, or None on a row that sends none.
    email: bool | None
    by: str
    note: str
    # The strategy bundle the session ran, which only a `BundleDrillRecord` stores.
    bundle: ClassVar[str | None] = None


@dataclass(frozen=True)
class BundleDrillRecord(DrillRecord):
    """The record of a drill whose session ran a strategy bundle, by the bundle's SHA-256.

    A drill's record stands outside the run it tested, so it names both, as `Plan` does.
    """

    bundle: str = field(kw_only=True)


def read_drill_record(data: bytes) -> DrillRecord:
    """A stored drill record of either format, or a `CodecError`."""
    try:
        record = decode(data, DrillRecord)
    except CodecError:
        record = decode(data, BundleDrillRecord)
        if record.format != BUNDLE_DRILL_RECORD_FORMAT or not is_sha256(record.bundle):
            raise CodecError("a drill record that names no bundle by its SHA-256") from None
    return record


DRILLS: Mapping[str, Drill] = MappingProxyType(
    {
        "supervisor-restarted": Drill("A supervisor restarted mid-run", "paper", push=True),
        "metadata-fence": Drill("The drill on the metadata fence", "paper", push=False),
        "broker-key-routes": Drill("The drill on the broker key", "paper", push=False),
        "broker-key-read": Drill("Reading the broker key", "paper", push=False),
        "protected-stores-write": Drill("Writing the protected stores", "live", push=False),
        "store-rollback": Drill(
            "Roll an infrastructure change back and forward again", "paper", push=False
        ),
        "absent-switch": Drill("An absent switch", "paper", push=False),
        "absent-partition": Drill("An absent partition", "paper", push=False),
        "push-topic": Drill("The push topic", "paper", push=True),
        "stored-halt": Drill("A stage stored a halt that names no earlier one", "paper", push=True),
        "move-flag": Drill(
            "A close, or a quote's midpoint, past the written multiple of the lookback's "
            "standard deviation, which alerts and halts nothing",
            "paper",
            push=True,
        ),
        "named-pulls": Drill(
            "Two named pulls on `shadow1`", "Before paper relies on a clear by name", push=False
        ),
        "outcome-window": Drill(
            "A strategy's outcome match found a dropped or duplicated outcome",
            "paper",
            push=True,
        ),
        "order-given-up": Drill("An order in doubt given up as `Lost`", "paper", push=True),
        "switch-cancel-late": Drill(
            "A cancel the kill switch's pass waits on, left pending past its deadline",
            "paper",
            push=True,
        ),
        "clock": Drill(
            "The machine's clock is past its bound of a time server, a server's last answer is "
            "too old, a server has given no answer, or no time server was asked",
            "paper",
            push=True,
        ),
        "sync-late": Drill(
            "Execution's sync thread has finished no pass for 6 minutes", "paper", push=True
        ),
        "clock-near": Drill(
            "The machine's clock nears its bound of a time server, which halts nothing",
            "paper",
            push=True,
        ),
        "claim-no-runner": Drill("The send stage's claim names no runner", "paper", push=True),
        "claim-wait-long": Drill(
            "The send stage waits more than 70 seconds on a live call's claim",
            "paper",
            push=True,
        ),
        "kill-switch": Drill("Kill switch pulled, and its cancels are done", "paper", push=True),
        "dead-man": Drill("Dead-man", "paper", push=True),
        "restart-cap": Drill(
            "A component the order path depends on reaches its restart cap across its "
            "instances in a session, which halts the run",
            "paper",
            push=True,
        ),
        "startup-check": Drill("A release fails a Startup check", "paper", push=False),
        "restart-switch-crash": Drill(
            "Flip a restart switch, then crash the component", "paper", push=False
        ),
        "restart-switch-execution": Drill(
            "Kill execution with its switch off", "paper", push=False
        ),
        "shipper-behind": Drill(
            "The log buffer's fill passes 75% of its bound, or a log line has waited an hour for "
            "the log store",
            "paper",
            push=True,
        ),
        "shipper-load": Drill(
            "The host's journal takes log lines at the rate where planning another log shipper "
            "starts",
            "paper",
            push=True,
        ),
        "shipper-suppressed": Drill(
            "The host's journal suppressed lines of a runtime unit", "paper", push=True
        ),
        "supervisor-stale": Drill(
            "No supervisor instance's heartbeat is fresh", "paper", push=True
        ),
        "strategy-bundle": Drill(
            "A strategy bundle through a session, and one nobody stored",
            "Before paper runs a strategy bundle",
            push=True,
        ),
    }
)


@dataclass(frozen=True)
class OpeningAlarm:
    """One alarm that must exist before a registered sample opens on paper.

    - `row` is the alarm's row in docs/halts-and-drills.md, word for word.
    - `waits_on` is the issue that has yet to build it, or `None` once it is built. The pull
      request that builds it takes the number out.
    - `tests_alone` names the test file of an alarm no drill can fire, which passes at every
      opening on its tests, since CI runs them on each release. It is empty for the rest.
    """

    row: str
    waits_on: int | None = None
    tests_alone: str = ""


# Each row whose gate is `paper` in that page's `### Alarms on strategy samples` and
# `### Alarms on a fill and a quote`, in the page's order.
OPENING_ALARMS: tuple[OpeningAlarm, ...] = (
    OpeningAlarm("A strategy's outcome match found a dropped or duplicated outcome"),
    OpeningAlarm("A strategy's retiring result was reached, or its measure could not be computed"),
    OpeningAlarm("A session's retiring check could not be measured, which alone halts nothing"),
    OpeningAlarm(
        "A retiring check, an outcome match, or the check of orders back to their causes has "
        "stopped"
    ),
    OpeningAlarm("An invalid stress move, or a lost registration"),
    OpeningAlarm("A strategy's registered sample ended"),
    OpeningAlarm("The journal and the stored records name different open samples"),
    OpeningAlarm(
        "An adding order the gate passed has no finite positive worst loss journaled",
        tests_alone="tests/test_journal_initial_risk.py",
    ),
    OpeningAlarm("The daily report's last run is past its bound"),
    OpeningAlarm("A decision is not compared with the replay"),
    OpeningAlarm("A decision differs from its replay"),
    OpeningAlarm("A paper session's comparison with its replay found an error"),
    OpeningAlarm(
        "A paper session's comparison cannot read the session's recorded inputs, journaled "
        "orders or fills"
    ),
    OpeningAlarm("A session has no result of its comparison with its replay within its bound"),
    OpeningAlarm("Paper runs a release that no overnight replay has run an open sample on"),
    OpeningAlarm("A release changes an order of an open sample"),
    OpeningAlarm("A release's replay of a sample cannot read a decision"),
    OpeningAlarm("A release's replay of a sample nears or passes its time limit"),
    OpeningAlarm("A price of unstated kind"),
    OpeningAlarm(
        "A quote fails the age and status check, its written widest spread and a crossed, "
        "non-positive or missing price among it"
    ),
    OpeningAlarm(
        "A `decision` entry names no snapshot, constraints or valuation, or names another file "
        "than the one stored, or the stored constraints hold none of the order's strategy or two"
    ),
    OpeningAlarm("A write of a snapshot or a halt failed"),
    OpeningAlarm("A lone leg a written time after its pair's first fill"),
    OpeningAlarm(
        "A lone leg after the close, which the read after the close finds where the legs of one "
        "strategy's decision have not each filled the same share of what they asked"
    ),
    OpeningAlarm("A lone-leg time or bound is missing"),
    OpeningAlarm("A report figure is missing"),
    OpeningAlarm("The check of fills went silent"),
    OpeningAlarm("Execution's sync thread has finished no pass for 6 minutes"),
    OpeningAlarm("A close after a broker's trade is first planned"),
    OpeningAlarm("A close under a fired loss stop", tests_alone="tests/test_close_past_stop.py"),
    OpeningAlarm(
        "A close of a strategy its retiring check halted", tests_alone="tests/test_send_close.py"
    ),
    OpeningAlarm("A leg of a close stays open"),
)


_UTC_FORMS = ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ")


def utc_z_time(value: object) -> datetime | None:
    """`value` read as a UTC time written with a `Z`, with up to six fractional digits or none.

    It is `None` where `value` is no such time, so each caller says why in its own words.
    """
    if isinstance(value, str):
        for form in _UTC_FORMS:
            try:
                return datetime.strptime(value, form).replace(tzinfo=UTC)
            except ValueError:
                continue
    return None


@dataclass(frozen=True)
class MoveDrill:
    """The one move flag a drill plants in shadow's data: at which decision, on what, how far.

    `multiple` stands in for the written spike multiple when the midpoint of
    `instrument`'s quote at `decision_at` is judged, and for nothing else.
    """

    decision_at: datetime
    instrument: InstrumentId
    multiple: Decimal


# The one format of a move drill blob `read_move_drill` reads, which moves apart from the
# faults blob's `DRILL_FORMAT`, so a change to one blob never refuses the other.
MOVE_DRILL_FORMAT = 1
_MOVE_MEMBERS = {"format", "decision_at", "instrument", "multiple"}
# A multiple is digits, with a fraction or none, so a float's rounding never reaches the rule.
_MULTIPLE = re.compile(r"[0-9]+(\.[0-9]+)?")


def read_move_drill(data: bytes, instruments: Collection[str]) -> MoveDrill:
    """The move flag a run's move drill blob plants, or `ValueError` saying why it plants none.

    The blob is a JSON object of four members: `format`, which is 1,
    `decision_at`, a UTC time written with a `Z` as `read_drill` takes one,
    `instrument`, one of `instruments`, which are those the run reads, and
    `multiple`, a decimal above 0 written as a string of digits, such as
    `"0.5"`. Nothing else is read, and any other member is refused.
    """
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"it is not JSON: {error}") from None
    except RecursionError:
        raise ValueError("it is not JSON this reader can take, since it nests too deeply") from None
    if not isinstance(body, dict) or set(body) != _MOVE_MEMBERS:
        raise ValueError(
            'it is not an object of exactly "format", "decision_at", "instrument" and "multiple"'
        )
    if body["format"] != MOVE_DRILL_FORMAT or type(body["format"]) is not int:
        raise ValueError(f"its format is {body['format']!r}, not {MOVE_DRILL_FORMAT}")
    decision_at = utc_z_time(body["decision_at"])
    if decision_at is None:
        raise ValueError(
            f"its decision_at is {body['decision_at']!r}, not a UTC time such as "
            "2026-12-04T20:40:00Z"
        )
    instrument = body["instrument"]
    if not isinstance(instrument, str) or instrument not in instruments:
        read = ", ".join(sorted(instruments))
        raise ValueError(f"its instrument is {instrument!r}, not one the run reads, {read}")
    multiple = body["multiple"]
    if not isinstance(multiple, str) or not _MULTIPLE.fullmatch(multiple):
        raise ValueError(f'its multiple is {multiple!r}, not a string of digits such as "0.5"')
    if Decimal(multiple) <= 0:
        raise ValueError(f"its multiple is {multiple}, not above 0")
    return MoveDrill(decision_at, InstrumentId(instrument), Decimal(multiple))
