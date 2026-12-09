"""The dead-man ping, sent after each decision and at each ping-only entry unless withheld.

healthchecks.io's check for a deployment pages the owner when its pings stop,
through its own route, outside AWS. healthchecks.io notifies only when a check
changes state, so monitoring sends success pings alone, and a decision that dies
or hangs before this step sends none. 07-deployment.md's `#### Environment rule
9: what each CloudWatch check guarantees` asks how the owner learns of a push the
channel refused. The answer is this withhold, in three cases.

1. **A page monitoring owes.** While a page it claimed has no sent record
   because the channel refused it, monitoring sends no ping, so the dead-man
   check pages through healthchecks.io's own route. As it starts, monitoring
   holds owed every claim of its run, every flag claim and every claim under
   `load/`, with no sent record, and a listing of them the store will not give
   withholds too, so a restart forgets no refused page within a run, and a flag
   claim or a claim under `load/` is held in every run. #277 covers a run's own
   pages in the next run.
2. **A push the forwarder had refused.** The forwarder on the host writes the
   latest refusal to a marker and never removes it. Each ping and each withhold
   is a `PingRecord` at `heartbeat_key(deployment, "monitoring", at)`, which
   says whether it withheld. Monitoring withholds every ping until it has
   recorded a withhold after the refusal, and then every ping for
   `WITHHOLD_FOR` from that first withhold, which exceeds the check's 16-minute
   grace. A ping sent after the refusal but before the forwarder wrote its
   marker therefore starts nothing. So every ping due within the grace of the
   first missed one is withheld, the check goes down once and pages whatever
   the spacing of the decisions, and the first ping after the hour brings it
   back up. A marker that cannot be read, and a list of the records that the
   store does not give, withhold the ping too, since either could hide a
   refusal. A refusal older than `SETTLED_AFTER`, six days, withholds nothing,
   because the bucket keeps these records a week and its withhold has passed.

3. **A push of monitoring's own refused with no claim behind it**, because the
   store would not take the claim either, counts as a refusal the forwarder
   marked, timed when it was refused, since nothing can push it again. Its time
   is kept in a file in monitoring's own memory-backed state directory, so a
   restart of monitoring's unit keeps it. A reboot empties that directory, a
   second instance does not read the first one's file, and a time that cannot
   be written is not kept, so any of these within the hour drops this case's
   withhold, and the last says so in the reason where monitoring's own refusal
   is the later one. Three faults in a row reach that. A kept time that cannot
   be read back reads as now and says so, where it is the later one too.

The hour is measured on each instance's own clock against records any instance
wrote, so it assumes their clocks agree within the clock watch's bound, which
pages long before a skew that matters. It also assumes every instance reads one
forwarder's marker, as on slice 1's one VM. On the cluster of three, a refusal
on any host must withhold every instance's ping, which the scale-out of
07-deployment.md's `### Rule 11: an environment scales out to a cluster of three
VMs` has to build.

The price is a dead-man page that means a dead run, a channel that refuses, or a
halt of monitoring's own, which pages why no ping comes.
The check's description says to read the host's journal for a refused push,
which tells the two apart. halts-and-drills.md's `#### What each reason of a
withheld ping asks` says what to read, since the forwarder writes no line of its
own for a refusal and a refusal while the check is down brings no page.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from ithildinruntime.core import (
    Alerts,
    BlobStore,
    CodecError,
    PingRefused,
    StoreError,
    decode,
    encode,
    heartbeat_key,
    heartbeats_prefix,
    read_heartbeat_time,
    sha256_of,
)

__all__ = [
    "SETTLED_AFTER",
    "WITHHOLD_FOR",
    "WRITER",
    "DeadMan",
    "PingRecord",
    "Pinged",
    "unreadable",
]

WRITER = "monitoring"
# How long every ping is withheld from the first withhold after a refused push: past the
# dead-man check's 16-minute grace, `HEARTBEAT_GRACE`, which tests/test_monitoring.py holds
# it above.
WITHHOLD_FOR = timedelta(hours=1)
_FORMAT = 1
# The bucket keeps heartbeats a week, under the lifecycle rule design.md's `### Rule 1: Object
# Lock and the lifecycle rules` names, so a refusal older than this has had its withhold and its
# record may be gone. It withholds nothing, or each expiry would start a fresh hour. A rule that
# kept heartbeats less than this would page once more at each expiry, which fails safe.
SETTLED_AFTER = timedelta(days=6)


def unreadable(error: BaseException) -> str:
    """Why a file could not be read, in words a person acts on: it cannot be opened, or is corrupt.

    An `OSError`, such as a `PermissionError`, means the file or its directory
    cannot be opened, which an owner or a mount fixes. Any other error means
    what is in it is no marker, which deleting or repairing it fixes.
    """
    if isinstance(error, OSError):
        return f"monitoring cannot open it: {type(error).__name__}"
    return f"it is corrupt: {type(error).__name__}"


@dataclass(frozen=True)
class PingRecord:
    """One ping's last step, a decision's or an entry's: who recorded it, when, and if withheld.

    It is written before the ping is tried. Only a withhold counts for anything, so
    a ping that went with its record refused, or a record of a ping that then
    failed, changes nothing the next decision or entry decides.
    """

    format: int
    writer: str
    at: datetime
    withheld: bool


@dataclass(frozen=True)
class Pinged:
    """Whether the ping went, why not where it did not, and whether it was sent and failed."""

    sent: bool
    why: str
    failed: bool = False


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
        first ping after a refusal records a withhold of its own before it, so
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

    def finish(
        self,
        owed: Sequence[str],
        refused_here: datetime | None = None,
        refused_here_why: str | None = None,
        unlisted: Sequence[str] = (),
    ) -> Pinged:
        """Ping, unless a page is owed, a refused push still holds the ping back, or a
        prefix of claims could not be listed as monitoring started (`unlisted`).

        A refusal holds it back until a withhold is recorded after it, and for
        `WITHHOLD_FOR` from that first withhold. `refused_here` is when a push of
        monitoring's own with no claim behind it was refused, and `refused_here_why`
        is what to say of it where its time is not that refusal's own. Every check
        runs, and every cause that holds the ping back is named, a refused push by
        the later of the forwarder's and monitoring's own, which sets the hour, and
        the forwarder's on a tie.
        """
        now = self._now()
        causes: list[str] = []
        if owed:
            causes.append(
                f"{len(owed)} page(s) are still owed, refused by the channel or held by a claim "
                "monitoring cannot read, or found with no sent record as monitoring started"
            )
        if unlisted:
            causes.append(
                f"monitoring's claims under {', '.join(unlisted)} could not be listed as it "
                "started, so a page refused before then cannot be ruled out"
            )
        try:
            refused = self._refused_at()
        except Exception as error:
            # A marker that cannot be read could hide a refusal, so it withholds the ping.
            causes.append(
                f"the forwarder's marker of a refused push cannot be read, {unreadable(error)}"
            )
            refused = None
        said = (
            f"a push the forwarder sent was refused at {refused:%Y-%m-%dT%H:%M:%S}Z"
            if refused
            else ""
        )
        if refused_here is not None and (refused is None or refused_here > refused):
            # A push of monitoring's own refused with no claim to push it again.
            refused = refused_here
            said = refused_here_why or (
                f"a push of monitoring's own was refused at {refused_here:%Y-%m-%dT%H:%M:%S}Z"
            )
        if refused is not None and now - refused <= SETTLED_AFTER:
            try:
                first = self.first_withheld(refused)
            except StoreError as error:
                causes.append(
                    "monitoring's records of its pings could not be listed, so a refused "
                    f"push cannot be ruled out: {type(error).__name__}"
                )
            else:
                if first is None or now - first < WITHHOLD_FOR:
                    causes.append(said)
        why = ", and ".join(causes)
        record = encode(
            PingRecord(format=_FORMAT, writer=self._instance, at=now, withheld=bool(why))
        )
        try:
            self._store.create(
                heartbeat_key(self._deployment, WRITER, now), record, sha256_of(record)
            )
        except StoreError as error:
            # With no record of a withhold, each later ping withholds again until one is
            # written, which holds the check down, so the journal line says why.
            if why:
                why += f", and its record could not be written: {type(error).__name__}"
        if why:
            return Pinged(False, why)
        try:
            self._alerts.heartbeat()
        except PingRefused as error:
            # Its words name the service's answer and carry no address, as core.ports says.
            return Pinged(False, f"the ping failed: {error}", failed=True)
        except Exception as error:
            # Any other error's words may carry the check's address, so only its type is named.
            return Pinged(False, f"the ping failed: {type(error).__name__}", failed=True)
        return Pinged(True, "")
