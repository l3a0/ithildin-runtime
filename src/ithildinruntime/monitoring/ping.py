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
   latest refusal to a marker and never removes it. Monitoring withholds the
   first ping after each refusal, and every ping for `WITHHOLD_FOR` after that
   first withhold, which exceeds the check's 45-minute grace. So every ping due
   within the grace of the first missed one is withheld, the check goes down
   once and pages whatever the spacing of the decisions, and the first ping
   after the hour brings it back up. Each ping and each withhold is recorded at
   `heartbeat_key(deployment, "monitoring", at)`, whose keys the next decision
   lists from the refusal on. A marker that cannot be read withholds the ping
   too, since it could hide a refusal.

The price is a dead-man page that means a dead run or a channel that refuses.
The check's description says to read the host's journal for a refused push,
which tells the two apart.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ithildinruntime.core import (
    Alerts,
    BlobStore,
    CodecError,
    Heartbeat,
    StoreError,
    decode,
    encode,
    heartbeat_key,
    heartbeats_prefix,
    sha256_of,
)

__all__ = ["WITHHOLD_FOR", "WRITER", "DeadMan", "Pinged"]

WRITER = "monitoring"
# How long after a refused push every ping is withheld: past the dead-man check's
# 45-minute grace, `HEARTBEAT_GRACE`, which tests/test_monitoring.py holds it above.
WITHHOLD_FOR = timedelta(hours=1)
_FORMAT = 1
# How far back monitoring looks for its own last ping. The bucket keeps heartbeats a week.
_LOOK_BACK = timedelta(days=8)
# How far past now a record's time may be and still count, for two clocks' difference.
_FUTURE_ALLOWANCE = timedelta(seconds=30)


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

    def last(self, now: datetime) -> datetime | None:
        """When monitoring last pinged or withheld its ping, from its newest record."""
        prefix = heartbeats_prefix(self._deployment, WRITER)
        after = heartbeat_key(self._deployment, WRITER, now - _LOOK_BACK)
        try:
            keys = sorted(self._store.list(prefix, after))
        except StoreError:
            return None
        for key in reversed(keys):
            try:
                at = decode(self._store.get(key), Heartbeat).at
            except (StoreError, CodecError):
                continue
            # A record that names a time to come would hide every later refusal, so it is skipped.
            if at - now <= _FUTURE_ALLOWANCE:
                return at
        return None

    def first_after(self, refused: datetime, now: datetime) -> datetime | None:
        """The first ping or withhold monitoring recorded after `refused`, or `None` if none was.

        The time is the one each record's key names, which only monitoring's role
        writes, and a key that names a time to come is skipped.
        """
        prefix = heartbeats_prefix(self._deployment, WRITER)
        try:
            keys = sorted(
                self._store.list(prefix, heartbeat_key(self._deployment, WRITER, refused))
            )
        except StoreError:
            return None
        for key in keys:
            try:
                at = datetime.strptime(
                    key.removeprefix(prefix).removesuffix(".json"), "%Y%m%dT%H%M%S.%fZ"
                ).replace(tzinfo=UTC)
            except ValueError:
                continue
            if at > refused and at - now <= _FUTURE_ALLOWANCE:
                return at
        return None

    def finish(self, owed: Sequence[str]) -> Pinged:
        """Ping, unless a page is owed or a refused push is newer than the last ping."""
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
            if refused is not None:
                first = self.first_after(refused, now)
                if first is None or now - first < WITHHOLD_FOR:
                    why = f"the forwarder's push was refused at {refused:%Y-%m-%dT%H:%M:%S}Z"
        record = encode(Heartbeat(format=_FORMAT, writer=self._instance, at=now))
        try:
            self._store.create(
                heartbeat_key(self._deployment, WRITER, now), record, sha256_of(record)
            )
        except StoreError:
            # With no record, the next decision compares a refusal with an older ping, and at
            # worst withholds once more, which pages once more.
            pass
        if why:
            return Pinged(False, why)
        try:
            self._alerts.heartbeat()
        except Exception as error:
            return Pinged(False, f"the ping failed: {type(error).__name__}")
        return Pinged(True, "")
