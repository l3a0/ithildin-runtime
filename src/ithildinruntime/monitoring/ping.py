"""The dead-man ping, sent as each decision's last step unless a page is owed.

healthchecks.io's check for a deployment pages the owner when its pings stop,
through its own route, outside AWS. healthchecks.io notifies only when a check
changes state, so monitoring sends success pings alone, and a decision that dies
or hangs before this step sends none. 07-deployment.md's `#### Environment rule
9: what each CloudWatch check guarantees` asks how the owner learns of a push the
channel refused. The answer is this withhold, in two cases.

1. **A page monitoring owes.** While a page it claimed has no sent record
   because the channel refused it, monitoring sends no ping, so the dead-man
   check pages through healthchecks.io's own route.
2. **A push the forwarder had refused.** The forwarder on the host writes the
   latest refusal to a marker and never removes it. Each ping and each withhold
   is a `PingRecord` at `heartbeat_key(deployment, "monitoring", at)`, which
   says whether it withheld. Monitoring withholds every ping until it has
   recorded a withhold after the refusal, and then every ping for
   `WITHHOLD_FOR` from that first withhold, which exceeds the check's 45-minute
   grace. A ping sent after the refusal but before the forwarder wrote its
   marker therefore starts nothing. So every ping due within the grace of the
   first missed one is withheld, the check goes down once and pages whatever
   the spacing of the decisions, and the first ping after the hour brings it
   back up. A marker that cannot be read, and a list of the records that the
   store does not give, withhold the ping too, since either could hide a
   refusal. A refusal older than `SETTLED_AFTER`, six days, withholds nothing,
   because the bucket keeps these records a week and its withhold has passed.

The price is a dead-man page that means a dead run or a channel that refuses.
The check's description says to read the host's journal for a refused push,
which tells the two apart.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from ithildinruntime.core import (
    Alerts,
    BlobStore,
    CodecError,
    StoreError,
    decode,
    encode,
    heartbeat_key,
    heartbeats_prefix,
    read_heartbeat_time,
    sha256_of,
)

__all__ = ["SETTLED_AFTER", "WITHHOLD_FOR", "WRITER", "DeadMan", "PingRecord", "Pinged"]

WRITER = "monitoring"
# How long every ping is withheld from the first withhold after a refused push: past the
# dead-man check's 45-minute grace, `HEARTBEAT_GRACE`, which tests/test_monitoring.py holds
# it above.
WITHHOLD_FOR = timedelta(hours=1)
_FORMAT = 1
# The bucket keeps heartbeats a week, so a refusal older than this has had its withhold and
# its record may be gone. It withholds nothing, or each expiry would start a fresh hour.
SETTLED_AFTER = timedelta(days=6)


@dataclass(frozen=True)
class PingRecord:
    """One decision's last step: who recorded it, when, and whether it withheld the ping.

    It is written before the ping, so a ping that went has its record first.
    """

    format: int
    writer: str
    at: datetime
    withheld: bool


@dataclass(frozen=True)
class Pinged:
    """Whether the ping went, and why not where it did not."""

    sent: bool
    why: str


class DeadMan:
    """Pings the deployment's dead-man check through `alerts.heartbeat`, or withholds it."""

    def __init__(
        self,
        *,
        store: BlobStore,
        alerts: Alerts,
        deployment: str,
        instance: str,
        now: Callable[[], datetime],
        refused_at: Callable[[], datetime | None] = lambda: None,
    ) -> None:
        self._store = store
        self._alerts = alerts
        self._deployment = deployment
        self._instance = instance
        self._now = now
        self._refused_at = refused_at

    def first_withheld(self, refused: datetime) -> datetime | None:
        """The first withhold monitoring recorded after `refused`, or `None` if none was.

        It reads the records from the refusal on, in time order, and stops at the
        first that withheld, so it reads past only the pings that raced the
        forwarder's marker. A record it cannot read is skipped. A withhold dated in
        the future can only lengthen the withhold, which is the safe side, and the
        first decision after a refusal records a withhold of its own before it, so
        no time is checked against now. A list the store does not give raises
        `StoreError`.
        """
        prefix = heartbeats_prefix(self._deployment, WRITER)
        keys = sorted(self._store.list(prefix, heartbeat_key(self._deployment, WRITER, refused)))
        for key in keys:
            at = read_heartbeat_time(key)
            if at is None or at <= refused:
                continue
            try:
                record = decode(self._store.get(key), PingRecord)
            except (StoreError, CodecError):
                continue
            if record.withheld:
                return at
        return None

    def finish(self, owed: Sequence[str]) -> Pinged:
        """Ping, unless a page is owed or a refused push still holds the ping back.

        A refusal holds it back until a withhold is recorded after it, and for
        `WITHHOLD_FOR` from that first withhold.
        """
        now = self._now()
        why = ""
        if owed:
            why = (
                f"{len(owed)} page(s) are still owed, refused by the channel or held by a claim "
                "monitoring cannot read"
            )
        else:
            try:
                refused = self._refused_at()
            except Exception as error:
                # A marker that cannot be read could hide a refusal, so it withholds the ping.
                why = (
                    "the forwarder's marker of a refused push cannot be read: "
                    f"{type(error).__name__}"
                )
                refused = None
            if refused is not None and now - refused <= SETTLED_AFTER:
                try:
                    first = self.first_withheld(refused)
                except StoreError as error:
                    why = (
                        "monitoring's records of its pings could not be listed, so a refused "
                        f"push cannot be ruled out: {type(error).__name__}"
                    )
                else:
                    if first is None or now - first < WITHHOLD_FOR:
                        why = f"the forwarder's push was refused at {refused:%Y-%m-%dT%H:%M:%S}Z"
        record = encode(
            PingRecord(format=_FORMAT, writer=self._instance, at=now, withheld=bool(why))
        )
        try:
            self._store.create(
                heartbeat_key(self._deployment, WRITER, now), record, sha256_of(record)
            )
        except StoreError:
            # With no record of a withhold, the next decision withholds again, which at worst
            # takes the check down once more.
            pass
        if why:
            return Pinged(False, why)
        try:
            self._alerts.heartbeat()
        except Exception as error:
            return Pinged(False, f"the ping failed: {type(error).__name__}")
        return Pinged(True, "")
