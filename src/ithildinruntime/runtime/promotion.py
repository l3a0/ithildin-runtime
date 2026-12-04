"""What paper's promotion job reads and writes: shadow's health, paper's clearance, the record.

docs/architecture/07-deployment.md's environment rule 1 says a healthy shadow promotes to
paper, and environment rule 2 says what healthy means. `scripts/promote_paper.py` runs the
job's steps in order, and this module holds each step that reads or writes a bucket, so the
tests drive them over a folder store.

1. **Which digest a run judges.** The release of shadow's newest finished session, which
   is a run with a stop record, across every deployment shadow's table lists. Runs from the
   last `LOOK_BACK` are read, because a listing of a deployment's whole history grows with
   every decision. One digest a run, so a night the schedule drops never lets a later run
   promote an older digest over a newer one paper already runs.
2. **Whether paper has taken it.** A promotion record for the digest and paper's pin naming
   it mean the job is done. A record with a pin that names another digest is a run whose pin
   write failed after its record, or a rollback, which the block checks then refuse.
3. **Whether every deployment is healthy on it.** For each deployment, every finished
   session of the window whose stop names the digest must hold all of these, and at least
   `SESSIONS` such sessions and `DECISIONS` counted decisions must exist.
   - No run halt.
   - The plan names the digest, and the stop names the plan's release.
   - The comparison with a replay, found through the plan's last decision, names the digest
     and records every decision as `matched` or `explained`. A result it cannot read, or a
     decision `not compared` or that `differs`, keeps the digest unhealthy.
   - The dead-man check shows no `down` status change from the session's first expected
     ping to the read, and its `last_ping` is at or after the session's last expected ping.
     A read-only key cannot list pings, and no record holds a count from before the
     session, so no count is compared. The price is that one lost ping followed by another
     inside the check's grace goes unseen.
   A decision counts toward `DECISIONS` when every result the run stored for it lists no
   halt and the comparison matched it.
4. **Whether a block names it**, in shadow's bucket or paper's. A block read that fails
   refuses, rather than reading as no block.
5. **Whether paper is clear**: no open halt, which `core.open_firings` reads as `ithildin
   status` does, no loss stop fired, no kill switch set, no override stored, and no lease
   held past its expiry, which only a lost VM leaves. No code applies an override yet, so
   any override stored counts as not yet applied. A strategy's off switch does not count,
   because switching one strategy off says nothing against the digest.
6. **The promotion record**, created only where none exists. A re-run finds its own, reads it
   back, and goes on where it names the same digest.

A digest not yet healthy is `NotYet`, which pages nothing, because it waits for its sessions.
Every other refusal is `Refused` with a `Reason`, which the job reports as its metric's
dimension, so the page's first line names it.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from ithildinruntime.core import (
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    Account,
    BlobMissing,
    BlobStore,
    CodecError,
    DecisionResult,
    Halt,
    KeyExists,
    Lease,
    Plan,
    RunStop,
    StopState,
    StoreError,
    SwitchUnreadable,
    account_lease_key,
    blocked_record_key,
    decision_part,
    decode,
    decode_output,
    deploy_record_key,
    loss_stop_key,
    open_firings,
    output_key,
    plan_key,
    promotion_record_key,
    read_kill_switch,
    read_result_key,
    release_pin_key,
    result_key,
    run_halt_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.journal import Journal, read_stop
from ithildinruntime.monitoring.replay import Compared, ReplayResult

__all__ = [
    "DECISIONS",
    "LOOK_BACK",
    "SESSIONS",
    "Check",
    "Checks",
    "Health",
    "NotYet",
    "Reason",
    "Refused",
    "check_name",
    "clear",
    "deploy_commit",
    "healthy",
    "newest_digest",
    "not_blocked",
    "overrides_prefix",
    "promotion_record",
    "taken",
]

# Environment rule 2's N and M for slice 1: one session and one decision.
SESSIONS = 1
DECISIONS = 1
# How far back the job reads shadow's runs, from the day it runs.
LOOK_BACK = timedelta(days=14)
_MATCHES = (Compared.MATCHED, Compared.EXPLAINED)


class Reason(StrEnum):
    """Why a promotion was refused, which the job reports as its metric's dimension."""

    NOT_CLEAR = "paper-not-clear"
    BLOCKED = "blocked"
    READ_FAILED = "read-failed"
    # An attestation refused, a missing deploy record, an apply that did not pass, or a
    # record or pin write that failed.
    CHECK_FAILED = "check-failed"


class Refused(Exception):
    """A step that refused the promotion, with its reason and why in words that name no account."""

    def __init__(self, reason: Reason, why: str) -> None:
        super().__init__(why)
        self.reason = reason
        self.why = why


class NotYet(Exception):
    """A digest shadow is not yet healthy on, which waits for its sessions and pages nothing."""

    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


@dataclass(frozen=True)
class Check:
    """One dead-man check as healthchecks.io's read-only API shows it."""

    name: str
    unique_key: str
    last_ping: datetime | None


class Checks(Protocol):
    """The dead-man checks, read with a read-only key. Each read that fails raises `Refused`."""

    def find(self, name: str) -> Check:
        """The one check named `name`, refusing unless exactly one matches."""
        ...

    def downs(self, check: Check, since: datetime) -> Sequence[datetime]:
        """The time of each change to `down` at or after `since`."""
        ...


@dataclass(frozen=True)
class Health:
    """The counts that made a digest healthy, which the promotion record holds."""

    digest: str
    sessions: Mapping[str, tuple[str, ...]]
    decisions: Mapping[str, int]


def check_name(environment: str, deployment: str) -> str:
    """The dead-man check's name, after its environment and deployment, as the owner sets it."""
    return f"ithildin-{environment}-{deployment}"


def overrides_prefix(account: str) -> str:
    """The folder of an account's overrides, `core.override_key`'s parent."""
    return f"accounts/{account}/overrides/"


def _read(store: BlobStore, key: str, what: str) -> bytes | None:
    try:
        return store.get(key)
    except BlobMissing:
        return None
    except StoreError as error:
        raise Refused(Reason.READ_FAILED, f"{what} could not be read: {error.answer}") from None


def _decoded[T](store: BlobStore, key: str, kind: type[T], what: str) -> T | None:
    data = _read(store, key, what)
    if data is None:
        return None
    try:
        return decode(data, kind)
    except CodecError:
        raise Refused(Reason.READ_FAILED, f"{what} is not one this checkout reads") from None


def _listed(store: BlobStore, prefix: str, after: str | None, what: str) -> list[str]:
    try:
        return list(store.list(prefix, after))
    except StoreError as error:
        raise Refused(Reason.READ_FAILED, f"{what} could not be listed: {error.answer}") from None


def _stopped(shadow: BlobStore, deployment: str, now: datetime) -> dict[str, RunStop]:
    """Each run of the window with a stop record, by run, read once."""
    prefix = f"runs/{deployment}/"
    since = (now - LOOK_BACK).date()
    runs = set()
    for key in _listed(
        shadow, prefix, f"{prefix}{since.isoformat()}", f"shadow's runs of {deployment}"
    ):
        run, _, rest = key.removeprefix(prefix).partition("/")
        if rest == "stop.json" and _is_day(run) and run >= since.isoformat():
            runs.add(run)
    stops = {}
    for run in sorted(runs):
        stop = _decoded(shadow, run_stop_key(deployment, run), RunStop, f"run {run}'s stop record")
        if stop is None:
            raise Refused(Reason.READ_FAILED, f"run {run}'s stop record was listed and is gone")
        stops[run] = stop
    return stops


def _is_day(run: str) -> bool:
    try:
        return date.fromisoformat(run).isoformat() == run
    except ValueError:
        return False


def newest_digest(shadow: BlobStore, deployments: Iterable[str], now: datetime) -> str:
    """The release of shadow's newest finished session, across every deployment."""
    newest: tuple[str, str] | None = None
    for deployment in deployments:
        for run, stop in _stopped(shadow, deployment, now).items():
            if newest is None or run > newest[0]:
                newest = (run, stop.release)
    if newest is None:
        raise NotYet(f"shadow has finished no session since {(now - LOOK_BACK).date()}")
    return newest[1]


def taken(paper: BlobStore, digest: str) -> bool:
    """Whether paper holds a promotion record for the digest and its pin already names it."""
    record = _read(paper, promotion_record_key(digest), "paper's promotion record")
    if record is None:
        return False
    if _field(record, "digest") != digest:
        raise Refused(Reason.CHECK_FAILED, "paper's promotion record names another digest")
    pin = _read(paper, release_pin_key(), "paper's pin")
    return pin is not None and _field(pin, "digest") == digest


def _field(data: bytes, name: str) -> object:
    try:
        body = json.loads(data)
    except ValueError:
        return None
    return body.get(name) if isinstance(body, dict) else None


def healthy(
    shadow: BlobStore,
    environment: str,
    deployments: Iterable[str],
    digest: str,
    checks: Checks,
    now: datetime,
) -> Health:
    """Every deployment's counts on `digest`, or `NotYet` naming what falls short."""
    sessions: dict[str, tuple[str, ...]] = {}
    decisions: dict[str, int] = {}
    for deployment in deployments:
        check = checks.find(check_name(environment, deployment))
        on = {
            run: stop
            for run, stop in _stopped(shadow, deployment, now).items()
            if stop.release == digest
        }
        counted = 0
        for run in sorted(on):
            counted += _session(shadow, deployment, run, digest, check, checks)
        if len(on) < SESSIONS or counted < DECISIONS:
            raise NotYet(
                f"{deployment} has {len(on)} finished sessions and {counted} counted decisions "
                f"on the digest, short of {SESSIONS} and {DECISIONS}"
            )
        sessions[deployment] = tuple(sorted(on))
        decisions[deployment] = counted
    return Health(digest, sessions, decisions)


def _session(
    shadow: BlobStore, deployment: str, run: str, digest: str, check: Check, checks: Checks
) -> int:
    """The decisions one finished session counts, or `NotYet` where the session is not healthy."""
    where = f"{deployment}'s session {run}"
    if _read(shadow, run_halt_key(deployment, run), f"{where}'s run halt") is not None:
        raise NotYet(f"{where} halted its run")
    plan = _decoded(shadow, plan_key(deployment, run), Plan, f"{where}'s plan")
    if plan is None:
        raise Refused(Reason.READ_FAILED, f"{where} has a stop record and no plan")
    if plan.release != digest:
        raise NotYet(f"{where}'s plan names another release than its stop")
    if not plan.decisions:
        raise NotYet(f"{where}'s plan holds no decision")
    replay = _replay(shadow, deployment, run, plan)
    if replay.release != digest:
        raise NotYet(f"{where}'s comparison names another release")
    compared = {d.decision_at: d.end for d in replay.decisions}
    times = [d.at for d in plan.decisions]
    unmatched = [at for at in times if compared.get(at) not in _MATCHES]
    if unmatched:
        raise NotYet(
            f"{where}'s comparison with a replay does not match {len(unmatched)} of "
            f"{len(times)} decisions"
        )
    _pinged(where, check, checks, [*times, *plan.pings])
    halted = _halted_decisions(shadow, deployment, run, times)
    return len(times) - len(halted)


def _replay(shadow: BlobStore, deployment: str, run: str, plan: Plan) -> ReplayResult:
    """The session's comparison, found through the result of its plan's last decision."""
    where = f"{deployment}'s session {run}"
    last = max(d.at for d in plan.decisions)
    result = _decoded(
        shadow, result_key(deployment, run, last, REPLAY_STAGE), DecisionResult,
        f"{where}'s comparison result",
    )  # fmt: skip
    if result is None or result.halt is not None:
        raise NotYet(f"{where} stored no comparison with a replay")
    want = output_key(deployment, run, last, REPLAY_STAGE, REPLAY_OUTPUT)
    refs = [ref for ref in result.outputs if ref.key == want]
    if len(refs) != 1:
        raise NotYet(f"{where}'s comparison result lists no comparison")
    data = _read(shadow, want, f"{where}'s comparison")
    if data is None or sha256_of(data) != refs[0].sha256:
        raise NotYet(f"{where}'s comparison is missing or holds other bytes than its result names")
    try:
        file = decode_output(data, ReplayResult)
    except CodecError:
        raise NotYet(f"{where}'s comparison is not one this checkout reads") from None
    if len(file.entries) != 1:
        raise NotYet(f"{where}'s comparison holds {len(file.entries)} entries, not one")
    return file.entries[0]


def _pinged(where: str, check: Check, checks: Checks, expected: Sequence[datetime]) -> None:
    first, last = min(expected), max(expected)
    downs = checks.downs(check, first)
    if downs:
        raise NotYet(f"{where}'s dead-man check went down at {min(downs).isoformat()}")
    if check.last_ping is None or check.last_ping < last:
        raise NotYet(f"{where}'s dead-man check has no ping at or after the session's last")


def _halted_decisions(
    shadow: BlobStore, deployment: str, run: str, times: Sequence[datetime]
) -> set[datetime]:
    """Each decision with a result that lists a halt, or with no result at all."""
    prefix = f"runs/{deployment}/{run}/"
    by_part = {decision_part(at): at for at in times}
    found: dict[datetime, list[str]] = {at: [] for at in times}
    for key in _listed(shadow, prefix, None, f"{deployment}'s session {run}"):
        named = read_result_key(key)
        if named is not None and named[0] in by_part:
            found[by_part[named[0]]].append(key)
    halted = {at for at, keys in found.items() if not keys}
    for at, keys in found.items():
        for key in keys:
            result = _decoded(shadow, key, DecisionResult, f"the result at {key}")
            if result is None or result.halt is not None:
                halted.add(at)
    return halted


def deploy_commit(shadow: BlobStore, digest: str) -> str:
    """The commit shadow's deploy record names, which the attestation is checked against."""
    data = _read(shadow, deploy_record_key(digest), "shadow's deploy record")
    if data is None:
        raise Refused(Reason.CHECK_FAILED, "shadow holds no deploy record for the digest")
    commit = _field(data, "commit")
    if _field(data, "digest") != digest or not isinstance(commit, str):
        raise Refused(
            Reason.CHECK_FAILED, "shadow's deploy record names another digest or no commit"
        )
    return commit


def not_blocked(store: BlobStore, digest: str, bucket: str) -> None:
    """Refuse a digest a rollback blocked in `bucket`, or whose block record cannot be read."""
    try:
        store.head(blocked_record_key(digest))
    except BlobMissing:
        return
    except StoreError as error:
        raise Refused(
            Reason.READ_FAILED, f"{bucket}'s block record could not be read: {error.answer}"
        ) from None
    raise Refused(Reason.BLOCKED, f"a rollback blocked the digest in {bucket}'s bucket")


def clear(paper: BlobStore, account: Account, now: datetime) -> None:
    """Refuse while paper holds anything that stops it, or while a read of one fails."""
    name = account.name
    try:
        view = Journal(paper, name).view()
    except Halt:
        raise Refused(
            Reason.READ_FAILED, "paper's journal is not one this checkout reads"
        ) from None
    except StoreError as error:
        raise Refused(
            Reason.READ_FAILED, f"paper's journal could not be read: {error.answer}"
        ) from None
    failed: list[StoreError] = []

    def find(key: str) -> bytes | None:
        try:
            return paper.get(key)
        except BlobMissing:
            return None
        except StoreError as error:
            failed.append(error)
            raise

    def keys(prefix: str) -> list[str]:
        return _listed(paper, prefix, None, "paper's halts")

    firings = open_firings(
        keys, find, name, view.clears, {u.seq: view.clears_after(u.seq) for u in view.unmatched}
    )
    if failed:
        raise Refused(
            Reason.READ_FAILED,
            f"a blob the release test reads could not be read: {failed[0].answer}",
        )
    if firings:
        raise Refused(Reason.NOT_CLEAR, f"paper holds {len(firings)} open halts")
    state, error = read_stop(view.stop, lambda: paper.get(loss_stop_key(name)))
    if state is StopState.UNREADABLE:
        raise Refused(Reason.READ_FAILED, f"paper's loss stop could not be read: {_answer(error)}")
    if state is StopState.FIRED:
        raise Refused(Reason.NOT_CLEAR, "paper's loss stop has fired")
    try:
        pulled = read_kill_switch(paper, name)
    except SwitchUnreadable as unread:
        raise Refused(
            Reason.READ_FAILED, f"paper's kill switch could not be read: {_answer(unread.error)}"
        ) from None
    if pulled is not None:
        raise Refused(Reason.NOT_CLEAR, "paper's kill switch is set")
    if _listed(paper, overrides_prefix(name), None, "paper's overrides"):
        raise Refused(Reason.NOT_CLEAR, "paper holds an override not yet applied")
    lease = _decoded(paper, account_lease_key(name), Lease, "paper's lease")
    if (
        lease is not None
        and lease.handler is not None
        and lease.expires is not None
        and lease.expires <= now
    ):
        raise Refused(Reason.NOT_CLEAR, "paper's lease is held past its expiry, by a lost VM")


def _answer(error: BaseException | None) -> str:
    return error.answer if isinstance(error, StoreError) else type(error).__name__


def promotion_record(
    paper: BlobStore, health: Health, commit: str, run: str, now: datetime
) -> bool:
    """Create the promotion record, or read back an earlier run's. True where it is new."""
    record = {
        "format": 1,
        "digest": health.digest,
        "commit": commit,
        "sessions": {d: list(runs) for d, runs in health.sessions.items()},
        "decisions": dict(health.decisions),
        "run": run,
        "at": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
    }
    data = (json.dumps(record, sort_keys=True) + "\n").encode()
    key = promotion_record_key(health.digest)
    try:
        paper.create(key, data, sha256_of(data))
        return True
    except KeyExists:
        pass
    except StoreError as error:
        raise Refused(
            Reason.CHECK_FAILED, f"the promotion record could not be created: {error.answer}"
        ) from None
    kept = _read(paper, key, "the promotion record a run before created")
    if kept is None or _field(kept, "digest") != health.digest:
        raise Refused(
            Reason.CHECK_FAILED, "the promotion record kept for the digest names another digest"
        )
    return False
