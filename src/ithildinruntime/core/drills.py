"""A drill's record, and the drills a person records with `ithildin drill record`.

docs/halts-and-drills.md's `### How a drill counts toward a gate` says what a
record holds and when it passes. A gate reads these records later, so their
format is written here once and kept.

1. **One record per drill run.** It names the row of halts-and-drills.md the
   drill ran, the row's gate, the environment, the deployment and the session
   the drill ran in, the digest that session's plan names, the UTC time it was
   recorded, whether the row's expected outcome held, and for a row that sends
   a push or an email, whether each arrived. It also names who recorded it, by
   the ARN AWS's STS gives the login, and what was seen, in a line that holds
   no address, account id, ARN, instance id, queue URL, ping id, boot id or topic name.
2. **Create-only.** Each record is a blob of its own at
   `drills/<drill>/<UTC time>.json`, written only where no blob stands, so a
   failed run is never written over by a passing one.
3. **Only the drills a part has built steps for.** `DRILLS` lists each drill
   the tool records, by a short name, with its row's exact words and gate, and
   `tests/test_drills.py` fails a row the doc does not hold with that gate. A
   part that writes the steps of another row adds it here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType

from .records import _Record

__all__ = ["DRILLS", "DRILL_RECORD_FORMAT", "Drill", "DrillRecord"]

DRILL_RECORD_FORMAT = 1


@dataclass(frozen=True)
class Drill:
    """One row of halts-and-drills.md a person drills, and what its record must say."""

    row: str
    gate: str
    # Whether the record says if a push arrived: a row with an alarm, and the push topic's.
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


DRILLS: Mapping[str, Drill] = MappingProxyType(
    {
        "supervisor-restarted": Drill("A supervisor restarted mid-run", "paper", push=True),
        "metadata-fence": Drill("The drill on the metadata fence", "paper", push=False),
        "broker-key-routes": Drill("The drill on the broker key", "paper", push=False),
        "broker-key-read": Drill("Reading the broker key", "paper", push=False),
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
        "switch-cancel-late": Drill(
            "A cancel the kill switch's pass waits on, left pending past its deadline",
            "paper",
            push=True,
        ),
    }
)
