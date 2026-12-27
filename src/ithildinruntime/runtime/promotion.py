"""What paper's promotion job reads and writes: shadow's health, paper's pin, the record.

docs/architecture/07-deployment.md's environment rule 1 says shadow's release promotes to
paper, and that while paper has a registered sample open each new release is held until the
owner starts the job by hand with a reason, and then waits for shadow to be healthy on it.
Environment rule 2 says what healthy means. `runtime.sample.open_samples` says which samples
are open. `scripts/promote_paper.py` runs the job's steps in order, and this module holds
each step that reads or writes a bucket, so the tests drive them over a folder store.

1. **Which digest a run judges.** The digest shadow's pin names, which `shadow_digest`
   reads, so paper takes shadow's newest deploy. While a sample is open, the one shadow last
   finished a session on, which `newest_digest` reads. One digest a run, so a night the schedule
   drops never lets a later run promote an older digest over a newer one paper already runs.
2. **Whether paper has taken it.** Paper's pin never moves to a digest shadow deployed
   before the one the pin names, by shadow's deploy records. So the run ends where the pin
   names the digest and paper holds its record, or names a digest deployed later or at the
   same instant, as a shadow rolled back by hand leaves. `taken` says why.
3. **Whether a comparison differs, and whether every deployment is healthy on it.** With a
   sample open or not, `differences` holds the digest where a finished session on it, since
   shadow's deploy record of it, has a decision that no stored comparison matched, or a run
   with no stop stored one that does not match. A session still running that has stored no
   comparison holds nothing. While a sample is open, for each deployment, every finished
   session of the last `LOOK_BACK` whose stop names the digest must hold all of these, and at
   least `SESSIONS` such sessions and `DECISIONS` counted decisions must exist.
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
   halt and the comparison matched it. `Health.halted` says how many of a counted session's
   decisions halted, which the job prints and which holds nothing back.
   A session that a halting drill's record names counts toward neither number, because a
   halt the owner planted says nothing about the release. `drilled` reads those records from
   shadow's bucket. The session is still judged like any other, so a record only takes
   evidence away, and never lets a digest through.
   While a sample is open, a run whose plan holds ping-only entries and no decision is no
   session, such as a weekday market holiday's run, or an early close's whose decisions all
   fell at or after its close. It counts toward neither number, and keeps the digest waiting
   where it has a run halt, its plan names another release than its stop, the session table
   holds a full trading day on its date or does not cover that date, or the dead-man check
   fails on its own expected pings. A plan with neither a decision nor a ping keeps the digest
   waiting.
4. **Whether a block names it**, in shadow's bucket or paper's, and **whether a pause on
   promotion stands** in paper's. A block covers one digest, while a pause refuses every
   digest until a person resumes promotion, so a rollback's fault that the next merge carries
   again is not promoted. `not_paused` lists the pause's one key, because the promotion role
   already lists the bucket, and refuses with `Reason.PAUSED`, so the page says a person's
   pause stands. A block or pause read that fails refuses, rather than reading as neither.
5. **The promotion record**, created only where none exists, saying whether the run waited
   for shadow's health, which sessions a drill halted, and, where the owner took the release
   by hand while a sample was open, the reason, the replays it owes and every commit it
   carries. A re-run finds its own, reads it back, and goes on where it names the same digest
   and owes the same replays.

A digest a sample holds, or one not yet healthy, is `NotYet`, which pages nothing.
Every other refusal is `Refused` with a `Reason`, which the job reports as its metric's
dimension, so the page's first line names it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from ithildinruntime.core import (
    DRILL_RECORD_FORMAT,
    DRILLS,
    REPLAY_OUTPUT,
    REPLAY_STAGE,
    BlobMissing,
    BlobStore,
    CodecError,
    DecisionResult,
    DrillRecord,
    KeyExists,
    Plan,
    RunStop,
    StoreError,
    blocked_record_key,
    decision_part,
    decode,
    decode_output,
    deploy_record_key,
    drill_records_prefix,
    load_sessions,
    match_keys,
    output_key,
    plan_key,
    promotion_pause_key,
    promotion_record_key,
    read_result_key,
    release_pin_key,
    result_key,
    run_halt_key,
    run_stop_key,
    sha256_of,
)
from ithildinruntime.monitoring.replay import Compared, ReplayResult

__all__ = [
    "DECISIONS",
    "LOOK_BACK",
    "SESSIONS",
    "ByHand",
    "Check",
    "Checks",
    "Health",
    "NotYet",
    "Reason",
    "Refused",
    "check_name",
    "deploy_commit",
    "differences",
    "drilled",
    "healthy",
    "halted_words",
    "left_out_words",
    "newest_digest",
    "not_blocked",
    "not_paused",
    "pinned",
    "promotion_record",
    "shadow_digest",
    "taken",
    "unwaited",
]

# Environment rule 2's N and M for slice 1: one session and one decision.
SESSIONS = 1
DECISIONS = 1
# How far back the job reads shadow's runs, from the day it runs, while a sample is open. A
# listing of a deployment's whole history grows with every decision.
# `differences` reads back to shadow's deploy record of the digest, with a sample open or not.
LOOK_BACK = timedelta(days=14)
_MATCHES = (Compared.MATCHED, Compared.EXPLAINED)
# A digest as a pin names it, which every key built from one requires too.
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class Reason(StrEnum):
    """Why a promotion was refused, which the job reports as its metric's dimension."""

    BLOCKED = "blocked"
    # A person paused promotion, such as before a rollback, until they resume it.
    PAUSED = "promotion-paused"
    READ_FAILED = "read-failed"
    # An attestation refused, a deploy record missing, naming another digest, or naming no
    # time or no commit, an apply that did not pass, a pin naming no digest, shadow's pin
    # missing, a promotion
    # record naming another digest, a record or pin write that failed, or a step that raised.
    CHECK_FAILED = "check-failed"


class Refused(Exception):
    """A step that refused the promotion, with its reason and why in words that name no account."""

    def __init__(self, reason: Reason, why: str) -> None:
        super().__init__(why)
        self.reason = reason
        self.why = why


class NotYet(Exception):
    """A digest that waits, for an open sample or for shadow's sessions, and pages nothing."""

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
    """The counts that made a digest healthy, which the promotion record holds.

    `waited` is false where the run did not wait for shadow's health, because no registered
    sample was open on paper, and the counts are then empty.
    `drilled` names each session a drill halted, which neither count holds, by its deployment
    and its date, with the keys of the drill records that name it.
    `halted` counts the halted decisions of each session `sessions` counts that has any, by its
    deployment and its date. No drill record names such a session.
    """

    digest: str
    sessions: Mapping[str, tuple[str, ...]]
    decisions: Mapping[str, int]
    waited: bool
    drilled: Mapping[str, Mapping[str, tuple[str, ...]]]
    halted: Mapping[str, Mapping[str, int]]


@dataclass(frozen=True)
class ByHand:
    """What a release the owner took by hand carries, which its promotion record keeps.

    `owed` names each sample that was open, as `runtime.sample.replays_owed` gives it, and the
    sample's verdict waits for a replay of the release over its sessions. `replaced` is the
    digest paper's pin named, and `commits` every commit of `main` after that digest's, newest
    first, which the replay covers. All three are empty where no sample was open.
    """

    reason: str
    owed: Sequence[Mapping[str, str]] = ()
    replaced: str | None = None
    commits: tuple[str, ...] = ()


def unwaited(digest: str) -> Health:
    """What the record holds where the run did not wait for shadow's health: no counts."""
    return Health(digest, {}, {}, False, {}, {})


def check_name(environment: str, deployment: str) -> str:
    """The dead-man check's name, after its environment and deployment, as the owner sets it."""
    return f"ithildin-{environment}-{deployment}"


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


@dataclass(frozen=True)
class Newest:
    """The release a run by hand judges while a sample is open.

    `session` is the finished session it came from, or None where every run was passed over, and
    then `digest` is the newest run's. `passed` names each run passed over, and why.
    """

    digest: str
    session: str | None
    passed: tuple[str, ...]


def newest_digest(shadow: BlobStore, deployments: Iterable[str], now: datetime) -> Newest:
    """The release of shadow's newest finished session, and each run passed over to find it.

    A run by hand during a sample judges this one, since shadow's pin moves with every merge and
    a release merged since the session has none to be healthy on. Two runs are passed over,
    because `healthy` counts neither, so either would keep an earlier healthy release from paper:
    a market holiday's, which holds no decision, and a session a drill halted. A run with no
    decision on a trading day, an early close included, is never passed over, because its release
    may have lost that day's decisions. Where every run is passed over, the newest one's release
    stands, and `healthy` says why it waits.
    """
    runs = sorted(
        (
            (run, deployment, stop.release)
            for deployment in deployments
            for run, stop in _stopped(shadow, deployment, now).items()
        ),
        reverse=True,
    )
    if not runs:
        raise NotYet(f"shadow has finished no run since {(now - LOOK_BACK).date()}")
    table = load_sessions()
    passed: list[str] = []
    for run, deployment, release in runs:
        where = f"{deployment}'s session {run}"
        plan = _decoded(shadow, plan_key(deployment, run), Plan, f"{where}'s plan")
        if plan is not None and not plan.decisions:
            day = date.fromisoformat(run)
            closed = table.first <= day <= table.last and day not in table.sessions
            if not (closed and plan.pings):
                return Newest(release, where, tuple(passed))
            passed.append(f"{where} on {release}, which held no decision")
            continue
        keys = drilled(shadow, release, now).get((deployment, run))
        if keys is None:
            return Newest(release, where, tuple(passed))
        passed.append(f"{where} on {release}, which a drill halted, by {' and '.join(keys)}")
    return Newest(runs[0][2], None, tuple(passed))


def shadow_digest(shadow: BlobStore) -> str:
    """The digest shadow's pin names, which is the newest one shadow deployed.

    Only the deploy job and a rollback write shadow's pin, and the deploy job writes it after
    the digest's deploy record, so step 4 finds that record for every digest this returns.
    A shadow rolled back by hand names an earlier digest, which step 2 never moves paper back
    to. A pin that is missing or names no digest refuses, because missing input means stop.
    """
    pin = _read(shadow, release_pin_key(), "shadow's pin")
    if pin is None:
        raise Refused(Reason.CHECK_FAILED, "shadow holds no pin")
    digest = _field(pin, "digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise Refused(Reason.CHECK_FAILED, "shadow's pin names no digest")
    return digest


def taken(paper: BlobStore, shadow: BlobStore, digest: str) -> str | None:
    """Why the run ends with nothing written, or None where it goes on.

    Paper's pin never moves to a digest shadow deployed before the one the pin names. So the
    run ends where the pin names the digest and paper holds its promotion record, or where the
    pin names a digest shadow deployed after this one or at the same instant, as a shadow
    rolled back by hand leaves.
    It goes on where paper has no pin, or where the pin names a digest shadow deployed before
    this one, which a new promotion and a pin write that failed after its record both leave.
    It also goes on, and writes the record, where the pin names the digest and paper holds no
    promotion record, which only a pin written by hand leaves.
    Shadow's deploy records give each digest's time, and every digest paper takes has one.
    It refuses under `check-failed` where paper's promotion record of the digest names
    another digest, where the pin names no digest, or where the pin names another digest and
    shadow's deploy record of either one is missing, names another digest or names no time.
    """
    record = _read(paper, promotion_record_key(digest), "paper's promotion record")
    if record is not None and _field(record, "digest") != digest:
        raise Refused(Reason.CHECK_FAILED, "paper's promotion record names another digest")
    pin = _read(paper, release_pin_key(), "paper's pin")
    if pin is None:
        return None
    pinned = _field(pin, "digest")
    if pinned == digest:
        return None if record is None else "Paper's pin already names the digest"
    if not isinstance(pinned, str):
        raise Refused(Reason.CHECK_FAILED, "paper's pin names no digest")
    if _deployed_at(shadow, pinned, "paper's pinned digest") >= _deployed_at(
        shadow, digest, "the digest"
    ):
        return (
            "Paper's pin names a digest shadow deployed after this one or at the same instant, "
            "so paper keeps it"
        )
    return None


def pinned(paper: BlobStore) -> str | None:
    """The digest paper's pin names, or None where paper has no pin."""
    pin = _read(paper, release_pin_key(), "paper's pin")
    if pin is None:
        return None
    digest = _field(pin, "digest")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise Refused(Reason.CHECK_FAILED, "paper's pin names no digest")
    return digest


def _deployed_at(shadow: BlobStore, digest: str, which: str) -> datetime:
    """When shadow's deploy record says it deployed the digest."""
    try:
        data = _read(shadow, deploy_record_key(digest), f"shadow's deploy record of {which}")
    except ValueError:
        raise Refused(Reason.CHECK_FAILED, "paper's pin names no digest") from None
    if data is None:
        raise Refused(Reason.CHECK_FAILED, f"shadow holds no deploy record of {which}")
    at = _field(data, "at")
    try:
        when = datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        when = None
    if _field(data, "digest") != digest:
        raise Refused(
            Reason.CHECK_FAILED, f"shadow's deploy record of {which} names another digest"
        )
    if when is None or when.tzinfo is None:
        raise Refused(Reason.CHECK_FAILED, f"shadow's deploy record of {which} names no time")
    return when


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
    """Every deployment's counts on `digest`, or `NotYet` naming what falls short.

    A session a halting drill's record names is judged like any other and then left out of
    both counts.
    """
    records = drilled(shadow, digest, now)
    sessions: dict[str, tuple[str, ...]] = {}
    decisions: dict[str, int] = {}
    left_out: dict[str, dict[str, tuple[str, ...]]] = {}
    halts: dict[str, dict[str, int]] = {}
    for deployment in deployments:
        check = checks.find(check_name(environment, deployment))
        on = {
            run: stop
            for run, stop in _stopped(shadow, deployment, now).items()
            if stop.release == digest
        }
        counted = 0
        ran = []
        out: dict[str, tuple[str, ...]] = {}
        for run in sorted(on):
            decided = _session(shadow, deployment, run, digest, check, checks)
            if decided is None:
                continue
            count, halted = decided
            if (deployment, run) in records:
                out[run] = records[deployment, run]
                continue
            ran.append(run)
            counted += count
            if halted:
                halts.setdefault(deployment, {})[run] = halted
        if len(ran) < SESSIONS or counted < DECISIONS:
            besides = f", leaving out {left_out_words({deployment: out})}" if out else ""
            raise NotYet(
                f"{deployment} has {len(ran)} finished sessions and {counted} counted decisions "
                f"on the digest, short of {SESSIONS} and {DECISIONS}{besides}"
            )
        sessions[deployment] = tuple(ran)
        decisions[deployment] = counted
        if out:
            left_out[deployment] = out
    return Health(digest, sessions, decisions, True, left_out, halts)


def drilled(
    shadow: BlobStore, digest: str, now: datetime
) -> dict[tuple[str, str], tuple[str, ...]]:
    """Each deployment's session on `digest` that a halting drill's record names, with its keys.

    It reads the records of each drill `DRILLS` marks as halting, whether the drill held or
    failed, from the first day `healthy` reads. A record is written on or after its session's
    date, so none of a session in the window is older. A record that cannot be read refuses,
    rather than reading as no drill, and is named by its key alone, because its `by` names
    the account and the job's log is public. A name `ithildin drill record` never writes
    refuses too, and is not printed, because its text could hold anything.
    """
    since = f"{(now - LOOK_BACK).date():%Y%m%d}"
    found: dict[tuple[str, str], tuple[str, ...]] = {}
    for drill in sorted(name for name, known in DRILLS.items() if known.halts):
        prefix = drill_records_prefix(drill)
        what = f"shadow's {drill} drill records"
        keys = _listed(shadow, prefix, f"{prefix}{since}", what)
        if match_keys(keys, prefix) != keys:
            raise Refused(Reason.READ_FAILED, f"{what} hold a name no drill record has")
        for key in keys:
            record = _decoded(shadow, key, DrillRecord, f"the drill record at {key}")
            if record is None:
                raise Refused(
                    Reason.READ_FAILED, f"the drill record at {key} was listed and is gone"
                )
            if record.format != DRILL_RECORD_FORMAT:
                raise Refused(
                    Reason.READ_FAILED, f"the drill record at {key} is not one this checkout reads"
                )
            if record.digest == digest:
                session = (record.deployment, record.session)
                found[session] = (*found.get(session, ()), key)
    return found


def left_out_words(drilled: Mapping[str, Mapping[str, tuple[str, ...]]]) -> str:
    """The sessions a drill halted, in words, each with its deployment and its records' keys.

    The job's log is public, so the words hold nothing else a record says.
    """
    named = [
        f"{deployment}'s {run}, by {' and '.join(keys)}"
        for deployment, runs in sorted(drilled.items())
        for run, keys in sorted(runs.items())
    ]
    count = f"{len(named)} session{'' if len(named) == 1 else 's'}"
    return f"{count} a drill halted: {', '.join(named)}"


def halted_words(halted: Mapping[str, Mapping[str, int]]) -> list[str]:
    """A line for each counted session with a halt, which no drill record names."""
    return [
        f"{deployment}'s {run} counts with {count} decision{'' if count == 1 else 's'} that "
        "halted, and no drill record names it"
        for deployment, runs in sorted(halted.items())
        for run, count in sorted(runs.items())
    ]


def differences(shadow: BlobStore, deployments: Iterable[str], digest: str) -> None:
    """Hold `digest` where any comparison shadow stored on it does not match a decision.

    The run calls this in place of `healthy` while no registered sample is open on paper, so
    it waits for no session, and after `healthy` while one is, since `healthy` reads only the
    runs that stopped. It reads every run since shadow's deploy record of the digest,
    whether the run stopped, halted, or ended with no record, so a difference holds the digest
    for as long as shadow keeps it. For each run whose plan names the digest and holds a
    decision:

    1. Where a comparison with a replay is stored, it must name the digest and record every
       decision of the plan, each entry for it, as `matched` or `explained`.
    2. Where none is stored, or its result halted, a run that stopped holds the digest, since
       a finished session always stores one. A run with no stop, still running, halted or
       lost, holds nothing, since its halt or its silence pages on its own.

    A comparison that names a decision its plan does not, and a run that stored a decision and
    no plan, refuse, since the supervisor never leaves either. A hold is `NotYet`, which pages
    nothing, because the comparison pages each difference,
    each decision it did not compare, and its own halt. A plan and a stop that name different
    releases refuse under `check-failed`, which pages, because the supervisor writes the stop
    from the plan.
    """
    since = _deployed_at(shadow, digest, "the digest").date()
    for deployment in deployments:
        for run, held in _runs_since(shadow, deployment, since).items():
            where = f"{deployment}'s session {run}"
            plan = _decoded(shadow, plan_key(deployment, run), Plan, f"{where}'s plan")
            stop = _decoded(shadow, run_stop_key(deployment, run), RunStop, f"run {run}'s stop")
            if stop is None and "stop.json" in held:
                raise Refused(Reason.READ_FAILED, f"run {run}'s stop record was listed and is gone")
            if plan is None:
                if stop is not None and stop.release == digest:
                    raise Refused(Reason.READ_FAILED, f"{where} has a stop record and no plan")
                if any(_DECISION.fullmatch(name) for name in held):
                    raise Refused(Reason.READ_FAILED, f"{where} stored a decision and no plan")
                continue
            if stop is not None and stop.release != plan.release:
                raise Refused(
                    Reason.CHECK_FAILED, f"{where}'s plan names another release than its stop"
                )
            if plan.release != digest or not plan.decisions:
                continue
            if stop is None and not _stored(shadow, deployment, run, plan):
                continue
            replay = _replay(shadow, deployment, run, plan)
            if replay.release != digest:
                raise NotYet(f"{where}'s comparison names another release")
            ends: dict[datetime, list[Compared]] = {}
            for d in replay.decisions:
                ends.setdefault(d.decision_at, []).append(d.end)
            times = [d.at for d in plan.decisions]
            if set(ends) - set(times):
                raise Refused(
                    Reason.CHECK_FAILED, f"{where}'s comparison names a decision its plan does not"
                )
            unmatched = [
                at for at in times if not ends.get(at) or any(e not in _MATCHES for e in ends[at])
            ]
            if unmatched:
                raise NotYet(
                    f"{where}'s comparison with a replay does not match {len(unmatched)} of "
                    f"{len(times)} decisions, so the digest is held until a later one"
                )


_DECISION = re.compile(r"\d{8}T\d{6}Z")


def _runs_since(shadow: BlobStore, deployment: str, since: date) -> dict[str, set[str]]:
    """Each run from `since` on that stored anything, in order, with the names its folder holds."""
    prefix = f"runs/{deployment}/"
    runs: dict[str, set[str]] = {}
    for key in _listed(
        shadow, prefix, f"{prefix}{since.isoformat()}", f"shadow's runs of {deployment}"
    ):
        run, _, rest = key.removeprefix(prefix).partition("/")
        if _is_day(run) and run >= since.isoformat():
            runs.setdefault(run, set()).add(rest.partition("/")[0])
    return dict(sorted(runs.items()))


def _stored(shadow: BlobStore, deployment: str, run: str, plan: Plan) -> bool:
    """Whether the session stored a comparison result at its last decision with no halt."""
    last = max(d.at for d in plan.decisions)
    result = _decoded(
        shadow, result_key(deployment, run, last, REPLAY_STAGE), DecisionResult,
        f"{deployment}'s session {run}'s comparison result",
    )  # fmt: skip
    return result is not None and result.halt is None


def _session(
    shadow: BlobStore, deployment: str, run: str, digest: str, check: Check, checks: Checks
) -> tuple[int, int] | None:
    """The decisions one finished session counts and those that halted, or `NotYet` where the
    session is not healthy.

    A run whose plan holds ping-only entries and no decision, such as a weekday market
    holiday's, is no session, so it gives None once the session table shows no full trading
    day on its date and its ping check passes.
    """
    where = f"{deployment}'s session {run}"
    if _read(shadow, run_halt_key(deployment, run), f"{where}'s run halt") is not None:
        raise NotYet(f"{where} halted its run")
    plan = _decoded(shadow, plan_key(deployment, run), Plan, f"{where}'s plan")
    if plan is None:
        raise Refused(Reason.READ_FAILED, f"{where} has a stop record and no plan")
    if plan.release != digest:
        raise NotYet(f"{where}'s plan names another release than its stop")
    if not plan.decisions:
        if not plan.pings:
            raise NotYet(f"{where}'s plan holds no decision")
        _no_full_session(where, run)
        _pinged(where, check, checks, plan.pings)
        return None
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
    return len(times) - len(halted), len(halted)


def _no_full_session(where: str, run: str) -> None:
    """`NotYet` unless the session table holds no session on the run's day, or an early close.

    A plan with no decision on a full trading day means the release dropped that session's
    decisions, which is what shadow exists to catch, so it never reads as a holiday. The
    table is this checkout's, so a fault in the table itself that the release shares goes
    unseen here.
    """
    table = load_sessions()
    day = date.fromisoformat(run)
    if not table.first <= day <= table.last:
        raise NotYet(f"{where}'s plan holds no decision, on a day the session table does not cover")
    found = table.sessions.get(day)
    if found is not None and (found.close + found.utc_offset).time() >= table.regular_close():
        raise NotYet(f"{where}'s plan holds no decision, on a full trading day")


def _replay(shadow: BlobStore, deployment: str, run: str, plan: Plan) -> ReplayResult:
    """The session's comparison, found through the result of its plan's last decision.

    Where no comparison result is stored, it halted, or it lists no readable comparison, this
    waits with `NotYet`.
    """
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


def not_paused(paper: BlobStore) -> None:
    """Refuse every promotion while a pause stands in paper's bucket, or its listing fails.

    It lists the pause's own key as a prefix rather than reading it, because the promotion
    role lists the bucket already and holds no read of the key. A key that only starts with
    the pause's name is no pause.
    """
    key = promotion_pause_key()
    if key in _listed(paper, key, None, "paper's pause on promotion"):
        raise Refused(
            Reason.PAUSED,
            "a person paused promotion to paper, and the pause stands until "
            "`ithildin promotion resume` lifts it",
        )


def promotion_record(
    paper: BlobStore,
    health: Health,
    commit: str,
    run: str,
    now: datetime,
    by_hand: ByHand | None = None,
) -> bool:
    """Create the promotion record, or read back an earlier run's. True where it is new.

    One kept from before refuses where this run owes a replay and the record does not: it names
    another open sample, another release replaced or other commits. The record is never
    rewritten, so the sample's verdict would wait for the wrong replay, or for none.
    """
    owed = [dict(one) for one in by_hand.owed] if by_hand else []
    record = {
        "format": 1,
        "digest": health.digest,
        "commit": commit,
        "sessions": {d: list(runs) for d, runs in health.sessions.items()},
        "decisions": dict(health.decisions),
        "drilled": {
            d: {run: list(keys) for run, keys in runs.items()} for d, runs in health.drilled.items()
        },
        "waited_for_shadow": health.waited,
        "reason": by_hand.reason if by_hand else None,
        "replay_owed": owed,
        "replaced": by_hand.replaced if by_hand else None,
        "commits": list(by_hand.commits) if by_hand else [],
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
    if kept is None:
        raise Refused(Reason.CHECK_FAILED, "the promotion record a run before created is gone")
    if _field(kept, "digest") != health.digest:
        raise Refused(
            Reason.CHECK_FAILED, "the promotion record kept for the digest names another digest"
        )
    held = _field(kept, "replay_owed")
    names = {
        one.get("registration")
        for one in (held if isinstance(held, list) else [])
        if isinstance(one, dict)
    }
    same = by_hand is None or (
        _field(kept, "replaced") == by_hand.replaced
        and _field(kept, "commits") == list(by_hand.commits)
    )
    if owed and ({one["registration"] for one in owed} - names or not same):
        raise Refused(
            Reason.CHECK_FAILED,
            "the digest's promotion record is an earlier run's and does not hold the replay this "
            "one owes the open sample. "
            "Give paper the digest with `ithildin pin set`, which records the replay",
        )
    return False
